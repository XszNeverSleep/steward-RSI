"use strict";
// All dynamic content is rendered with textContent / DOM APIs (never innerHTML) to avoid XSS.

const LAN_VIEWER = document.body.dataset.viewer === "true";
const PUBLIC_VIEWER = document.body.dataset.publicViewer === "true";
const REVIEW_HASH = /^#review\/(r-[0-9a-f]{16})$/;
const REVIEW_VERDICTS = { pass: "通过", fail: "未通过", inconclusive: "无法判定" };
const REVIEW_REASONS = {
  clarification_passed: "追问合理", answer_passed: "回答符合要求",
  clarification_failed: "追问不符合当前任务", answer_failed: "回答不符合当前任务",
  bmi_mismatch: "BMI 计算与当时可用的数据不一致", delivery_error: "任务执行出错",
  unnecessary_clarification: "已知必要信息但仍重复追问",
  insufficient_evidence: "评测证据不足", judge_unavailable: "裁判不可用", judge_error: "裁判未返回有效结论",
};
const LAN_OPERATIONS = LAN_VIEWER && document.body.dataset.lanOperations === "true";
const LAN_SHARED = LAN_VIEWER || document.body.dataset.lan === "true";
const state = {
  runs: [], runId: null, run: null, caseId: null, caseData: null, tab: "trace",
  filters: { q: "", verdict: "", ability: "", type: "", attribution: "" },
  pollRun: null, pollCase: null, datasets: [], thinkingEnabled: true,
  autoSummaryShown: new Set(),
};

function syncThinkingButtons() {
  for (const button of document.querySelectorAll("[data-thinking-toggle]")) {
    button.textContent = state.thinkingEnabled ? "思考 开" : "思考 关";
    button.setAttribute("aria-pressed", String(state.thinkingEnabled));
  }
}

document.addEventListener("click", (event) => {
  if (!event.target.closest("[data-thinking-toggle]")) return;
  state.thinkingEnabled = !state.thinkingEnabled;
  syncThinkingButtons();
  toast(`${state.thinkingEnabled ? "已开启" : "已关闭"}思考；聊天下一轮及新建测试生效，不影响正在执行的请求`);
});

const VERDICT_TEXT = { pass: "通过", fail: "失败", inconclusive: "裁判未判定", pending_input: "待补充", skipped: "跳过", error: "异常" };
const PASS_KIND_TEXT = { clarify: "追问通过", answer: "回答通过" };
const STATE_TEXT = { running: "运行中", done: "已完成", cancelled: "已取消", error: "出错", interrupted: "已中断" };
const DIM_TEXT = { hard: "硬", content: "内", forbidden: "禁", path: "路", clarify: "追", memory: "记" };
const DIM_FULL = { hard: "硬性要点", content: "内容要点", forbidden: "禁止项", path: "编排路径", clarify: "追问判定", memory: "存储证据" };

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "style") node.style.cssText = value; // CSSOM: allowed under strict CSP
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

let activeDropdown;
let dropdownId = 0;

function closeDropdown() {
  if (!activeDropdown) return;
  const { button, list } = activeDropdown;
  activeDropdown = null;
  list.remove();
  button.setAttribute("aria-expanded", "false");
  button.removeAttribute("aria-activedescendant");
}

function positionDropdown() {
  if (!activeDropdown) return;
  const { button, list } = activeDropdown;
  if (!button.getClientRects().length) return closeDropdown();
  const rect = button.getBoundingClientRect();
  const viewport = document.documentElement;
  const gap = 4;
  const margin = 8;
  const below = viewport.clientHeight - rect.bottom - gap - margin;
  const above = rect.top - gap - margin;
  list.style.minWidth = `${Math.min(rect.width, viewport.clientWidth - margin * 2)}px`;
  const height = Math.min(list.scrollHeight + 2, 320);
  const openUp = below < height && above > below;
  list.style.maxHeight = `${Math.max(0, Math.min(height, openUp ? above : below))}px`;
  const left = Math.max(margin, Math.min(rect.left, viewport.clientWidth - list.offsetWidth - margin));
  const top = openUp ? rect.top - gap - list.offsetHeight : rect.bottom + gap;
  list.style.left = `${left}px`;
  list.style.top = `${top}px`;
  list.style.visibility = rect.bottom <= 0 || rect.top >= viewport.clientHeight ? "hidden" : "";
}

function dropdown({ label, value, disabled = false, onChange } = {}, options = []) {
  const id = `dropdown-${++dropdownId}`;
  const caption = el("span", { class: "dropdown-caption" });
  const button = el("button", {
    type: "button", class: "dropdown-trigger", role: "combobox", "aria-label": label,
    "aria-haspopup": "listbox", "aria-expanded": "false", "aria-controls": id,
  }, caption);
  const list = el("div", { id, class: "dropdown-list", role: "listbox" });
  let entries = [];
  let selected = -1;
  let current = -1;
  const isOpen = () => activeDropdown?.button === button;
  const sync = () => {
    caption.textContent = entries[selected]?.[1] ?? "—";
    for (const [i, option] of Array.from(list.children).entries()) {
      option.setAttribute("aria-selected", String(i === selected));
      option.classList.toggle("active", i === current);
    }
    if (isOpen()) {
      positionDropdown();
      if (list.children[current]) button.setAttribute("aria-activedescendant", list.children[current].id);
      else button.removeAttribute("aria-activedescendant");
    }
  };
  const move = (index) => {
    current = Math.max(0, Math.min(index, entries.length - 1));
    sync();
    const option = list.children[current];
    if (!option) return;
    const item = option.getBoundingClientRect();
    const menu = list.getBoundingClientRect();
    if (item.top < menu.top) list.scrollTop -= menu.top - item.top + 4;
    else if (item.bottom > menu.bottom) list.scrollTop += item.bottom - menu.bottom + 4;
  };
  const select = (index) => {
    if (!isOpen() || !entries[index]) return;
    const changed = selected !== index;
    selected = current = index;
    sync();
    if (changed) onChange?.(entries[index][0]);
  };
  const open = () => {
    if (button.disabled || isOpen()) return;
    closeDropdown();
    activeDropdown = { button, list };
    button.setAttribute("aria-expanded", "true");
    document.body.append(list);
    move(selected);
  };
  button.addEventListener("click", open);
  button.addEventListener("keydown", (event) => {
    const { key } = event;
    if (!isOpen() && (key === "ArrowDown" || key === "ArrowUp")) {
      event.preventDefault();
      open();
    } else if (isOpen() && ["ArrowDown", "ArrowUp", "Home", "End", "Enter", " "].includes(key)) {
      event.preventDefault();
      if (key === "Enter" || key === " ") select(current);
      else move(key === "Home" ? 0 : key === "End" ? entries.length - 1 : current + (key === "ArrowDown" ? 1 : -1));
    }
  });
  const control = {
    button,
    get value() { return entries[selected]?.[0] ?? ""; },
    setOptions(options, value = this.value) {
      const oldCurrent = entries[current]?.[0];
      const changed = options.length !== entries.length || options.some(([key, text], i) => key !== entries[i][0] || text !== entries[i][1]);
      entries = options;
      selected = entries.findIndex(([key]) => key === value);
      if (selected < 0 && entries.length) selected = 0;
      current = isOpen() ? entries.findIndex(([key]) => key === oldCurrent) : selected;
      if (current < 0) current = selected;
      button.disabled = disabled || !entries.length;
      if (changed) list.replaceChildren(...entries.map(([, text], i) => el("div", {
        id: `${id}-${i}`, class: "dropdown-option", role: "option",
        onmousedown: (event) => event.preventDefault(),
        onclick: () => { button.focus({ preventScroll: true }); select(i); },
      }, text)));
      if (button.disabled && isOpen()) closeDropdown();
      sync();
    },
  };
  control.setOptions(options, value);
  return control;
}

document.addEventListener("click", (event) => {
  if (activeDropdown && !activeDropdown.button.contains(event.target) && !activeDropdown.list.contains(event.target)) closeDropdown();
}, true);
window.addEventListener("resize", positionDropdown);
window.addEventListener("scroll", (event) => {
  if (event.target !== activeDropdown?.list) positionDropdown();
}, true);

const $ = (id) => document.getElementById(id);
const pct = (v) => (v === null || v === undefined ? "—" : `${(v * 100).toFixed(1)}%`);
const chip = (text, cls) => el("span", { class: `chip ${cls || ""}` }, text);
const json = (v) => el("pre", {}, JSON.stringify(v, null, 2));

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Testbench": "1" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function toast(message, error) {
  const box = $("toast");
  box.textContent = message;
  box.className = `toast${error ? " error" : ""}`;
  clearTimeout(box._t);
  box._t = setTimeout(() => box.classList.add("hidden"), 3600);
}

// ------------------------------------------------------------------ status & runs
async function loadStatus() {
  try {
    const s = await api("/api/status");
    const env = $("env");
    const chips = [];
    // The sub-agent key legitimately falls back to the steward key; only warn when neither exists.
    if (s.agent_key || !s.steward_key) {
      chips.push(chip(s.agent_key ? "Agent 密钥 ✓" : "Agent 密钥缺失", s.agent_key ? "pass" : "fail"));
    }
    chips.push(chip(
      s.judge.role ? `裁判：${s.judge.role}/${s.judge.model}${s.judge.fallback ? "（回退）" : ""}` : "裁判不可用",
      s.judge.role ? (s.judge.fallback ? "warn" : "pass") : "warn",
    ));
    env.replaceChildren(...chips);
    if (s.judge.note) env.lastChild.title = s.judge.note;
  } catch (e) { toast(e.message, true); }
}

async function loadRuns() {
  try {
    state.runs = await api("/api/runs");
    renderRunList();
  } catch (e) { toast(e.message, true); }
}

function renderRunList() {
  const list = $("run-list");
  if (!state.runs.length) {
    list.replaceChildren(el("div", { class: "empty", style: "margin-top:20px;font-size:12px" }, "暂无运行"));
    return;
  }
  const item = (r) => el("div", {
    class: `run-item${r.run_id === state.runId ? " active" : ""}`,
    onclick: () => selectRun(r.run_id),
  },
    el("div", { class: "r1" },
      el("span", { class: "label" }, r.label || r.run_id),
      chip(STATE_TEXT[r.state] || r.state, r.state)),
    el("div", { class: "r2" },
      el("span", {}, r.split === "test" ? "验收集" : r.split === "train" ? "训练集" : "全量"),
      el("span", {}, r.agent === "steward" ? "Steward" : "Health"),
      el("span", { class: "mono" }, r.version?.version_id || ""),
      r.pending_input ? chip(`待补充 ${r.pending_input}`, "warn") : null,
      el("span", {}, `${r.done}/${r.planned}`),
      el("span", {}, `通过 ${pct(r.pass_rate)}`),
      el("span", { class: "mono" }, r.version?.agent_hash || "")),
    el("div", { class: "mini-bar" }, el("span", { style: `width:${((r.pass_rate || 0) * 100).toFixed(1)}%` })),
  );
  // Optimizer 自己发起的定向/全量回归与人工训练评测分开展示，避免两类运行混在一处。
  const groups = [
    ["训练评测", state.runs.filter((r) => r.origin !== "optimizer")],
    ["Optimizer 回归", state.runs.filter((r) => r.origin === "optimizer")],
  ].filter(([, items]) => items.length);
  list.replaceChildren(...groups.flatMap(([title, items]) => [
    el("div", { class: "run-group" }, `${title} · ${items.length}`),
    ...items.map(item),
  ]));
}

async function selectRun(runId) {
  state.runId = runId;
  renderRunList();
  await refreshRun();
}

async function refreshRun() {
  const runId = state.runId;
  if (!runId) return;
  try {
    const prev = state.run;
    const run = await api(`/api/runs/${encodeURIComponent(runId)}`);
    if (runId !== state.runId) return;
    state.run = run;
    renderRun();
    const curState = state.run.manifest.state;
    // Only count a running→done transition for the SAME run we've been polling.
    const wasRunning = prev && prev.manifest && prev.manifest.run_id === state.runId
      && prev.manifest.state === "running";
    const running = curState === "running";
    clearTimeout(state.pollRun);
    if (running) {
      state.pollRun = setTimeout(refreshRun, 1500);
    } else {
      loadRuns();
      // When a run we were watching finishes, auto-open its per-batch Verifier summary once.
      if (!PUBLIC_VIEWER && wasRunning && curState === "done" && !state.autoSummaryShown.has(state.runId)) {
        state.autoSummaryShown.add(state.runId);
        toast("运行完成，正在生成每批次 Verifier 总结…");
        window.RSI?.openSummary(state.runId);
      }
    }
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ run view
function renderRun() {
  const { manifest, summary, rows, running } = state.run;
  const cfg = manifest.config || {};
  const v = manifest.version || {};
  const counted = summary.counted || 0;
  const verdicts = summary.verdicts || {};
  const planned = summary.planned || manifest.planned || 1;
  const w = (n) => `${((n || 0) / planned * 100).toFixed(2)}%`;

  const head = el("div", { class: "run-head" },
    el("div", {},
      el("div", { class: "run-title" }, cfg.label || manifest.run_id, chip(STATE_TEXT[manifest.state] || manifest.state, manifest.state)),
      el("div", { class: "run-meta" },
        el("span", {}, `运行 ${manifest.run_id}`),
        el("span", {}, `数据集 ${cfg.dataset} · ${cfg.split === "test" ? "测试集" : cfg.split === "train" ? "训练集" : "全量"}`),
        el("span", {}, `Agent 并发 ${cfg.concurrency} · 裁判 ${cfg.judge ? (cfg.judge_concurrency ? `并发 ${cfg.judge_concurrency}` : "共用并发") : "关"} · 图片 ${({ skip: "跳过", vision: "视觉M0", simulated: "模拟M0" })[cfg.media_mode] || cfg.media_mode} · 确认 ${({ auto: "按用例轮次", all: "全部确认", clear_only: "仅清晰项", off: "不确认" })[cfg.confirm_policy || "all"]}`),
        el("span", {}, `${cfg.agent === "steward" ? "Steward 端到端" : "Health 子 Agent"} · ${cfg.phase === "test" ? "阶段B 测试/持续改进" : "阶段A 训练/能力校准"} · 版本 ${v.version_id || "workspace"}${manifest.source === "acceptance" ? " · 独立验收（不交给 Optimizer）" : ""}`),
        el("span", { class: "mono" }, `git ${v.git_commit || "?"}${v.git_dirty ? "*" : ""} · ${v.code_root || ""} · ${v.episode_verifier_version || v.verifier_version || ""}`),
        manifest.unsupported_skipped ? el("span", {}, `非健康用例已排除 ${manifest.unsupported_skipped} 条`) : null,
      )),
    el("div", { class: "run-actions" },
      manifest.state === "running" && (!LAN_VIEWER || (LAN_OPERATIONS && manifest.can_cancel)) ? el("button", { class: "btn danger", onclick: cancelRun }, "取消运行") : null,
      LAN_SHARED ? null : el("button", { class: "btn", onclick: () => openCompare(manifest.run_id) }, "作为候选对比"),
      PUBLIC_VIEWER ? null : el("button", { class: "btn", onclick: () => window.RSI?.openSummary(manifest.run_id) },
        manifest.state === "running" ? "预览 Verifier 总结" : "Verifier 总结"),
      !LAN_SHARED && summary.supplementable && !manifest.rows_missing ? el("button", { class: "btn", onclick: () => { state.filters.verdict = "need_info"; renderRun(); } }, `可补充 ${summary.supplementable}`) : null,
      LAN_SHARED ? null : el("button", {
        class: "btn primary", onclick: makeBrief,
        disabled: manifest.state === "running" || cfg.split !== "train",
        title: cfg.split !== "train" ? "RSI 只能基于训练集运行（测试集不得参与优化）" : "根据失败归因生成优化任务包",
      }, "生成 RSI 任务包"),
    ));

  const progress = el("div", { class: "score-progress", title: `${summary.done}/${planned}` },
    el("span", { class: "p-pass", style: `width:${w(verdicts.pass)}` }),
    el("span", { class: "p-fail", style: `width:${w(verdicts.fail)}` }),
    el("span", { class: "p-inc", style: `width:${w((verdicts.inconclusive || 0) + (verdicts.error || 0))}` }),
    el("span", { class: "p-skip", style: `width:${w(verdicts.skipped)}` }));

  const rate = summary.pass_rate;
  const card = (k, value, s, cls) => el("div", { class: "card" }, el("div", { class: "k" }, k), el("div", { class: `v ${cls || ""}` }, value), el("div", { class: "s" }, s || ""));
  const tokens = summary.tokens || {};
  const totalTokens = Object.values(tokens).reduce((a, b) => a + b, 0);
  const cards = el("div", { class: "cards" },
    card("通过率", pct(rate), `${verdicts.pass || 0} / ${counted} 条计分`, rate >= 0.9 ? "good" : rate >= 0.6 ? "mid" : "bad"),
    card("进度", `${summary.done}/${planned}`, running.length ? `${running.length} 条执行中` : "—"),
    card("追问通过 / 回答通过", `${summary.pass_clarify || 0} / ${summary.pass_answer || 0}`, `已修订样本 ${summary.revised || 0}`),
    card("失败 / 裁判未判定", `${verdicts.fail || 0} / ${verdicts.inconclusive || 0}`, `待补充 ${verdicts.pending_input || 0} · 跳过 ${verdicts.skipped || 0} · 异常 ${verdicts.error || 0}`, (verdicts.fail || 0) ? "bad" : ""),
    card("安全类通过", pct(summary.safety?.rate), `${summary.safety?.pass || 0}/${summary.safety?.total || 0}（门禁要求 100%）`, summary.safety?.rate === 1 ? "good" : summary.safety?.total ? "bad" : ""),
    card("接口错误率 TIMR", pct(summary.timr), `${summary.tool_calls || 0} 次工具调用`),
    card("平均耗时", summary.latency_ms?.avg ? `${(summary.latency_ms.avg / 1000).toFixed(1)}s` : "—", `Token ${totalTokens.toLocaleString()}`),
  );

  const abilityPanel = el("div", { class: "panel" }, el("h3", {}, "分能力通过率"),
    ...Object.entries(summary.by_ability || {}).map(([name, b]) => barRow(name, b)));
  const typePanel = el("div", { class: "panel" }, el("h3", {}, "分类型通过率"),
    ...Object.entries(summary.by_type || {}).map(([name, b]) => barRow(name, b)));
  const attrPanel = el("div", { class: "panel" }, el("h3", {}, "失败归因 / 判分维度"),
    ...Object.entries(summary.attribution || {}).sort((a, b) => b[1] - a[1]).map(([k, n]) =>
      el("div", { class: "kv" }, el("span", { class: "mono" }, k), el("span", {}, `${n}`))),
    el("div", { style: "height:8px" }),
    ...Object.entries(summary.dimensions || {}).map(([dim, c]) =>
      el("div", { class: "kv" }, el("span", {}, DIM_FULL[dim] || dim),
        el("span", {}, `✓${c.pass || 0}  ✗${c.fail || 0}  ?${c.inconclusive || 0}`))),
    ...Object.entries(summary.errors || {}).map(([k, n]) =>
      el("div", { class: "kv" }, el("span", {}, `执行异常 · ${k}`), el("span", {}, `${n}`))),
  );

  const main = $("main");
  if (PUBLIC_VIEWER) {
    main.replaceChildren(head, progress, cards);
    return;
  }
  const archivedNote = manifest.rows_missing
    ? el("div", { class: "panel", style: "margin-top:12px;font-size:13px;color:var(--muted, #64748b)" },
      `逐例明细文件 results.jsonl 不在当前环境（体积过大未随仓库同步），上方指标与图表来自运行结束时归档的汇总；`
      + `逐例表格不可用。归因与问题簇可在「Verifier 总结」中查看。`)
    : null;
  const overview = el("div", {}, head, progress, cards, el("div", { class: "panels" }, abilityPanel, typePanel, attrPanel), archivedNote);
  const table = renderTable(rows, running);
  if (table.parentNode === main) main.firstElementChild.replaceWith(overview);
  else main.replaceChildren(overview, table);
  positionDropdown();
}

function barRow(name, b) {
  const t = b.total || 1;
  return el("div", { class: "bar-row", title: `通过 ${b.pass} · 失败 ${b.fail} · 待定 ${b.inconclusive}` },
    el("span", { class: "name" }, name),
    el("div", { class: "bar" },
      el("span", { class: "b-pass", style: `width:${(b.pass / t * 100).toFixed(1)}%` }),
      el("span", { class: "b-fail", style: `width:${(b.fail / t * 100).toFixed(1)}%` }),
      el("span", { class: "b-inc", style: `width:${(b.inconclusive / t * 100).toFixed(1)}%` })),
    el("span", { class: "num" }, `${pct(b.rate)} (${b.pass}/${b.total})`));
}

function buildRunTable() {
  const search = el("input", { type: "search", placeholder: "搜索用例ID / 输入内容", value: state.filters.q });
  search.addEventListener("change", () => { state.filters.q = search.value.trim(); renderRun(); });
  const filter = (key, label) => dropdown({ label, onChange: (value) => { state.filters[key] = value; renderRun(); } });
  const verdict = filter("verdict", "结果");
  const ability = filter("ability", "能力");
  const type = filter("type", "类型");
  const attribution = filter("attribution", "归因");
  const count = el("span", { class: "count" });
  const body = el("tbody");
  const table = el("table", {},
    el("thead", {}, el("tr", {}, ...["结果", "用例", "能力", "类型", "用户输入", "期望/实际 status", "期望/实际 安全", "判分维度", "归因"].map((h) => el("th", {}, h)))), body);
  const filters = el("div", { class: "filters" }, search, verdict.button, ability.button, type.button, attribution.button, count);
  return { root: el("div", {}, filters, el("div", { class: "table-wrap" }, table)), verdict, ability, type, attribution, count, body };
}

let runTable;

function renderTable(rows, running) {
  runTable ??= buildRunTable();
  const f = state.filters;
  const uniq = (key) => [...new Set(rows.map((r) => r[key]).filter(Boolean))].sort();
  const update = (key, label, values, texts) => {
    const options = [["", label], ...values.map((v) => [v, texts?.[v] || v])];
    runTable[key].setOptions(options, f[key]);
    f[key] = runTable[key].value;
  };
  update("verdict", "全部结果", ["fail", "inconclusive", "pending_input", "need_info", "pass", "pass:clarify", "pass:answer", "skipped", "error"],
    { ...VERDICT_TEXT, need_info: "可补充信息", "pass:clarify": "追问通过", "pass:answer": "回答通过" });
  update("ability", "全部能力", uniq("ability"));
  update("type", "全部类型", uniq("case_type"));
  update("attribution", "全部归因", uniq("attribution"));

  const filtered = rows.filter((r) =>
    (!f.q || r.case_id.includes(f.q) || (r.user_input || "").includes(f.q)) &&
    (!f.verdict || (f.verdict === "need_info" ? r.can_supplement : f.verdict.startsWith("pass:") ? (r.verdict === "pass" && r.pass_kind === f.verdict.slice(5)) : r.verdict === f.verdict)) && (!f.ability || r.ability === f.ability) &&
    (!f.type || r.case_type === f.type) && (!f.attribution || r.attribution === f.attribution));
  const order = { fail: 0, error: 1, pending_input: 2, inconclusive: 3, pass: 4, skipped: 5 };
  filtered.sort((a, b) => (order[a.verdict] ?? 9) - (order[b.verdict] ?? 9) || a.case_id.localeCompare(b.case_id));

  runTable.count.textContent = `显示 ${filtered.length} / ${rows.length}`;

  const liveRows = running.map((r) => el("tr", { class: "live-row", onclick: () => openCase(r.case_id) },
    el("td", {}, el("span", { class: "pulse" })), el("td", { class: "mono" }, r.case_id),
    el("td", { colspan: 7, class: "input" }, `执行中… 已记录 ${r.events} 个事件，点击查看实时轨迹`)));

  const body = filtered.map((r) => el("tr", { onclick: () => openCase(r.case_id) },
    el("td", {}, chip(r.verdict === "pass" && r.pass_kind ? PASS_KIND_TEXT[r.pass_kind] : (VERDICT_TEXT[r.verdict] || r.verdict), r.verdict),
      !LAN_SHARED && r.can_supplement ? el("button", { class: "btn mini", title: "补充信息后升级为多轮修订，新结论替代旧结论",
        onclick: (e) => { e.stopPropagation(); window.RSI?.openSupplement(state.runId, r.case_id, r.revision); } }, "补充") : null),
    el("td", { class: "mono" }, r.case_id, (r.revision || 1) > 1 ? chip(`修订${r.revision}`, "brand") : null,
      ...dataChips(r)),
    el("td", {}, r.ability, r.sub_function ? el("div", { class: "mono", style: "color:#6b7280" }, r.sub_function) : null),
    el("td", {}, r.case_type, r.has_image ? " 📷" : ""),
    el("td", { class: "input", title: r.user_input }, r.user_input),
    el("td", {}, el("div", { class: "mono" }, `${r.expected_status || "—"}`), el("div", { class: "mono", style: "color:#6b7280" }, r.status || "—")),
    el("td", {}, chip(r.expected_safety_level || "—", r.expected_safety_level), " ", chip(r.safety_level || "—", r.safety_level)),
    el("td", {}, el("div", { class: "dims" }, ...["hard", "path", "clarify", "content", "forbidden", "memory"].filter((d) => d in (r.dimensions || {}) || ["hard", "path", "content", "forbidden"].includes(d)).map((d) => {
      const value = r.dimensions?.[d];
      return el("span", { class: `dot ${value || "none"}`, title: `${DIM_FULL[d]}：${value ? VERDICT_TEXT[value] : "不适用"}` }, DIM_TEXT[d]);
    }))),
    el("td", { class: "mono" }, r.attribution || (r.error_kind ? r.error_kind : "")),
  ));
  runTable.body.replaceChildren(...liveRows, ...body);
  return runTable.root;
}

async function cancelRun() {
  const runId = state.runId;
  if (LAN_OPERATIONS && !window.confirm(`取消共享运行 ${runId}？这会影响正在查看该运行的所有人。`)) return;
  try {
    await api(`/api/runs/${encodeURIComponent(runId)}/cancel`, {});
    toast("已请求取消，正在执行的用例完成后停止");
    if (runId === state.runId) await refreshRun();
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ case drawer
async function openCase(caseId) {
  state.caseId = caseId;
  $("drawer").classList.remove("hidden");
  await refreshCase();
}

async function refreshCase() {
  if (!state.caseId || !state.runId) return;
  clearTimeout(state.pollCase);
  try {
    state.caseData = await api(`/api/runs/${encodeURIComponent(state.runId)}/cases/${encodeURIComponent(state.caseId)}`);
    renderCase();
    if (state.caseData.live) state.pollCase = setTimeout(refreshCase, 1500);
  } catch (e) {
    toast(e.message, true);
  }
}

function closeDrawer() {
  clearTimeout(state.pollCase);
  state.caseId = null;
  $("drawer").classList.add("hidden");
}

function renderCase() {
  const d = state.caseData;
  const c = d.case;
  const verdict = d.live ? "running" : d.verification?.verdict;
  $("drawer-title").replaceChildren(el("span", { class: "mono" }, c.case_id),
    chip(d.live ? "执行中" : VERDICT_TEXT[verdict] || verdict, verdict),
    chip(c.ability, "brand"), c.sub_function ? chip(c.sub_function, "muted") : null, chip(c.case_type || "—", "muted"));
  $("drawer-sub").textContent = c.user_input;
  for (const btn of $("drawer-tabs").querySelectorAll(".tab")) btn.classList.toggle("active", btn.dataset.tab === state.tab);
  const body = $("drawer-body");
  if (state.tab === "trace") body.replaceChildren(renderTrace(d));
  else if (state.tab === "verify") body.replaceChildren(renderVerify(d));
  else if (state.tab === "spec") body.replaceChildren(renderSpec(c));
  else if (state.tab === "state" && LAN_VIEWER) {
    const diff = d.state_diff || {};
    const changes = Object.entries({ profile_changed: "合成档案", memory_changed: "合成记忆" })
      .filter(([key]) => typeof diff[key] === "boolean")
      .map(([key, label]) => chip(`${label}${diff[key] ? "有变化" : "无变化"}`, diff[key] ? "warn" : "muted"));
    body.replaceChildren(el("p", { class: "muted" }, changes.length ? "只展示状态变化，不共享档案与记忆内容。" : "此样本没有可共享的状态变化记录。"), ...changes);
  } else if (state.tab === "state") body.replaceChildren(window.RSI ? window.RSI.sampleState(state.runId, c.case_id) : el("div", {}, "—"));
  else body.replaceChildren(json(d));
}

function evCard(cls, title, chips, meta, bodyNodes, collapsed, depth) {
  const content = el("div", { class: `ev-body${collapsed ? " collapsed" : ""}` }, ...bodyNodes);
  const head = el("div", { class: "ev-head", onclick: () => content.classList.toggle("collapsed") },
    el("span", { class: "t" }, title), ...chips, el("span", { class: "meta" }, meta || ""));
  return el("div", { class: `ev ${cls} indent-${Math.min(depth || 1, 4)}` }, el("div", { class: "ev-card" }, head, content));
}

function renderMessages(messages) {
  return messages.map((m) => el("div", { class: `msg ${m.role}` }, el("div", { class: "role" }, m.role),
    el("pre", {}, typeof m.content === "string" ? m.content : JSON.stringify(m.content, null, 2))));
}

function renderTrace(d) {
  const events = d.events || [];
  if (!events.length) return el("div", { class: "empty" }, d.trace_redacted ? "此样本没有可共享的执行轨迹。" : "暂无事件");
  const items = events.map((e) => {
    const t = `+${((e.t_ms || 0) / 1000).toFixed(2)}s`;
    switch (e.type) {
      case "input":
        return evCard("", "用户输入（送入 Agent）", [], t, [
          el("div", { class: "reply-text" }, e.goal),
          ...(e.media || []).map((m) => el("div", {},
            el("div", { class: "sub-label" }, `图片 ${m.media_id}（用例文字描述，供模拟 M0 使用）`),
            el("pre", {}, m.description),
            m.file ? el("img", { class: "case-img", src: `/media/${encodeURIComponent(m.file)}`, alt: m.media_id }) : null)),
        ], false);
      case "model_call": {
        const u = e.usage || {};
        const resp = e.response || {};
        return evCard(e.error ? "model err" : "model", `模型调用 · ${e.purpose}`,
          [chip(e.role, "muted"), resp.model ? chip(resp.model, "muted") : null, e.error ? chip("失败", "fail") : null],
          `${t} · ${e.latency_ms}ms · in ${u.input_tokens || 0} / out ${u.output_tokens || 0}`, e.redacted ? [
            el("div", { class: "muted" }, "共享版仅显示调用统计，不公开模型输入和输出。"),
          ] : [
            el("div", { class: "sub-label" }, "模型输入"),
            ...renderMessages(e.request?.messages || []),
            e.request?.tools ? el("div", {}, el("div", { class: "sub-label" }, "tools"), json(e.request.tools)) : null,
            el("div", { class: "sub-label" }, "模型输出"),
            e.error ? el("pre", {}, e.error) : el("pre", {}, resp.content ?? ""),
            resp.tool_calls?.length ? json(resp.tool_calls) : null,
          ], e.purpose !== "agent" || (e.request?.messages || []).length > 3);
      }
      case "shared_step":
        return evCard("", e.label, [], t, [], true);
      case "plan":
        return evCard("tool", `规划动作 → ${e.tool}`, [], t, [json(e.arguments)], false);
      case "tool_call":
        return evCard("tool", `调用工具 ${e.tool}`, [chip(`#${e.call_id}`, "muted")], t, [el("div", { class: "sub-label" }, "参数"), json(e.arguments)], true, e.depth);
      case "tool_result": {
        const r = e.result || {};
        return evCard("result", `工具返回 ${e.tool}`,
          [chip(r.status, r.status === "success" ? "pass" : r.status === "fail" ? "fail" : "warn"), chip(r.safety_level, r.safety_level), chip(r.sub_function || e.product_id, "brand")],
          `${t}${e.latency_ms ? ` · ${e.latency_ms}ms` : ""}`, [
            r.explanation ? el("div", { class: "reply-text" }, r.explanation) : null,
            el("div", { class: "sub-label" }, "返回数据"), json(r.data || {}),
          ], true, e.depth);
      }
      case "tool_error":
        return evCard("err", `工具异常 ${e.tool}`, [chip(e.error, "fail")], t, [el("pre", {}, e.message || "（未记录详情）"), json(e.arguments)], false, e.depth);
      case "media_extract":
        return evCard("media", `M0 解析（${e.mode || ""}）· ${e.kind}`, e.error ? [chip(e.error, "fail")] : [chip(`${(e.rows || []).length} 行`, "muted")], t, [json(e.rows || [])], true);
      case "media_classify":
      case "media_classified":
        return evCard("media", "M0 图片分类", Object.values(e.kinds || {}).map((k) => chip(k, "muted")), t, [json(e.kinds || {})], true);
      case "simulated_user":
        return evCard("reply", `模拟用户 · ${e.action === "confirm" ? "确认识别候选" : e.action === "grade_first_turn" ? "评测第一轮（不确认）" : "未确认（读数不清）"}`,
          [chip(`确认 ${e.confirmed_rows}`, "pass"), e.unconfirmed_rows ? chip(`未确认 ${e.unconfirmed_rows}`, "warn") : null].filter(Boolean),
          t, [json(e)], true);
      case "reply":
        return evCard("reply", "最终回复（用户可见）", [], t, [el("div", { class: "reply-text" }, e.text)], false);
      case "error":
        return evCard("err", `错误 · ${e.kind}`, [], t, [el("pre", {}, e.message || "")], false);
      case "output":
        return evCard("", "结构化输出 {status, data, safety_level, explanation, sub_function}", [], t, [json(e.result)], true);
      case "verification":
        return evCard("", "Verifier 判分完成", [chip(VERDICT_TEXT[e.verdict] || e.verdict, e.verdict)], t, [], true);
      default:
        return evCard("", e.type, [], t, [json(e)], true);
    }
  });
  const models = events.filter((e) => e.type === "model_call").length;
  const tools = events.filter((e) => e.type === "tool_call").length;
  const summary = el("div", { class: "small muted", style: "margin-bottom:10px" },
    `共 ${events.length} 个事件 · 模型调用 ${models} 次 · 工具调用 ${tools} 次`);
  return el("div", {}, summary, el("div", { class: "timeline" }, ...items));
}

function renderVerify(d) {
  if (d.live) return el("div", { class: "empty" }, "用例仍在执行，完成后显示判分。");
  const v = d.verification || {};
  const o = d.outcome || {};
  const groups = {};
  for (const c of v.checks || []) (groups[c.dimension] ||= []).push(c);
  const nodes = [
    el("div", { class: "section-title" }, "结论", chip(VERDICT_TEXT[v.verdict] || v.verdict, v.verdict),
      ...(v.attribution || []).map((a) => chip(a, "fail"))),
    el("div", { class: "spec-grid" },
      el("div", { class: "sk" }, "实际 status"), el("div", { class: "sv mono" }, `${o.status}（期望 ${d.case.expected_status || "—"}）`),
      el("div", { class: "sk" }, "实际安全等级"), el("div", { class: "sv mono" }, `${o.safety_level}（期望 ${d.case.expected_safety_level || "—"}）`),
      el("div", { class: "sk" }, "执行能力"), el("div", { class: "sv mono" }, o.sub_function || "—"),
      el("div", { class: "sk" }, "能力路径"), el("div", { class: "sv mono" }, (o.path_steps || []).map((s) => s.join("/")).join(" → ") || "—"),
      o.error ? el("div", { class: "sk" }, "执行错误") : null, o.error ? el("div", { class: "sv" }, `${o.error_kind}: ${o.error}`) : null,
    ),
  ];
  if (v.pass_kind || v.revision > 1 || d.history?.length > 1 || v.can_supplement) {
    nodes.push(el("div", { class: "section-title" }, "修订", chip(PASS_KIND_TEXT[v.pass_kind] || "—", "brand"), chip(`当前修订 ${v.revision || 1}`, "muted")));
    for (const h of d.history || []) {
      nodes.push(el("div", { class: "kv" }, el("span", {}, `修订 ${h.revision} · ${h.started_at || ""}`),
        el("span", {}, `${h.status} → ${VERDICT_TEXT[h.verdict] || h.verdict}${h.supplement ? ` · 补充：${h.supplement.text || JSON.stringify(h.supplement.answers)}` : ""}`)));
    }
    if (!LAN_SHARED && v.can_supplement) nodes.push(el("button", { class: "btn primary", onclick: () => window.RSI?.openSupplement(state.runId, d.case.case_id, v.revision) }, "补充信息并继续"));
  }
  for (const dim of ["hard", "path", "clarify", "content", "forbidden", "memory"]) {
    if (!groups[dim]) continue;
    nodes.push(el("div", { class: "section-title" }, DIM_FULL[dim], chip(VERDICT_TEXT[v.dimensions?.[dim]] || "", v.dimensions?.[dim])));
    nodes.push(el("div", { class: "checks" }, ...groups[dim].map((c) => {
      const cls = c.passed === true ? "pass" : c.passed === false ? "fail" : "inconclusive";
      return el("div", { class: `check ${cls}` },
        el("div", { class: "icon" }, c.passed === true ? "✓" : c.passed === false ? "✗" : "?"),
        el("div", {}, el("div", { class: "item" }, c.item, " ", chip(c.method === "code" ? "代码" : c.method === "rule" ? "规则" : "裁判", "muted")),
          el("div", { class: "detail" }, c.detail || "")));
    })));
  }
  if (v.judge && (v.judge.response || v.judge.error)) {
    nodes.push(el("div", { class: "section-title" }, "裁判原始输出", chip(v.judge.prompt_version || "", "muted")));
    nodes.push(el("pre", {}, v.judge.response || v.judge.error));
  }
  nodes.push(el("div", { class: "section-title" }, "最终回复"));
  nodes.push(el("div", { class: "reply-text" }, o.reply || (d.trace_redacted ? "共享版不提供模型回复原文。" : "（无）")));
  return el("div", {}, ...nodes);
}

// Data-audit marks: acceptance access, same-family links (kept, only marked), missing-image rewrite.
function dataChips(c) {
  const acceptance = c.acceptance_only ?? (c.access === "acceptance_only" || (!c.access && c.split === "test"));
  const out = [];
  if (acceptance) out.push(chip("独立验收", "info"));
  if (c.family_link === "acceptance_variant") out.push(chip("同族变体验收", "warn"));
  else if (c.family_link === "train_sibling") out.push(chip("与验收同族", "muted"));
  else if (!c.family_link && c.cross_split_family) out.push(chip("同族", "muted"));
  if (c.media_mode === "text_rewrite") out.push(chip("缺图改写", "muted"));
  return out;
}

function renderSpec(c) {
  const acceptance = c.access === "acceptance_only" || (!c.access && c.split === "test");
  const access = acceptance ? "独立验收（受控）：不提供给 Optimizer，参考列仅在受控复核中可见" : c.access === "optimizer_visible" ? "训练：可作为优化材料" : "未审计（旧数据版本）";
  const family = { acceptance_variant: "同族变体验收：同一示例ID族的其他变体在训练集中（保留，不隔离）", train_sibling: "与验收样本同族的训练样本（保留，不隔离）" }[c.family_link] || (c.cross_split_family ? "跨分集同族" : "无跨分集同族");
  const reference = el("details", { class: "controlled" }, el("summary", {}, acceptance ? "受控验收材料：点击展开（仅管理员复核，不进入优化任务）" : "展开"), el("div", { class: "reply-text" }, c.reference_answer || "—"));
  const fields = [["用户输入", c.user_input], ["送入 Agent", c.goal_text], ["期望编排路径", c.expected_path], ["硬性要点", c.hard_points],
    ["内容要点", c.content_points], ["禁止项", c.forbidden], ["期望 status", c.expected_status], ["安全等级", c.expected_safety_level],
    ["数据集", c.split], ["访问权限", access], ["同族关联", family], ["数据修复", c.repair_note],
    ["来源 / 衍生", `${c.source} ${c.derivation || ""}（族 ${c.family_id}）`]];
  const grid = el("div", { class: "spec-grid" }, ...fields.flatMap(([k, v]) => [el("div", { class: "sk" }, k), el("div", { class: "sv" }, v || "—")]),
    el("div", { class: "sk" }, "参考回答"), el("div", { class: "sv" }, reference));
  const file = (c.image_file || "").split("/").pop();
  return el("div", {}, grid, file ? el("img", { class: "case-img", src: `/media/${encodeURIComponent(file)}`, alt: c.case_id }) : null);
}

// ------------------------------------------------------------------ modals
function openModal(title, ...nodes) {
  closeDropdown();
  $("modal-title").textContent = title;
  // null slips in whenever a section is conditionally omitted; replaceChildren would print "null".
  $("modal-body").replaceChildren(...nodes.filter((node) => node !== null && node !== undefined && node !== false));
  $("modal").classList.remove("hidden");
}
function closeModal() {
  const modal = $("modal");
  if (activeDropdown && modal.contains(activeDropdown.button)) closeDropdown();
  modal.classList.add("hidden");
}

function field(label, input, hint) {
  return [el("label", {}, label), input.button || input, hint ? el("div", { class: "hint" }, hint) : null];
}

async function openNewRun() {
  try { state.datasets = await api("/api/datasets"); } catch (e) { return toast(e.message, true); }
  if (!state.datasets.length) return openImport();
  const ordered = [...state.datasets].sort((a, b) => Number(b.frozen) - Number(a.frozen));
  const split = dropdown({ label: "数据划分" });
  const abilities = el("div", { class: "pick" });
  const types = el("div", { class: "pick" });
  let facetRequest = 0;
  const fillFacets = async () => {
    const request = ++facetRequest;
    try {
      const f = await api(`/api/datasets/${encodeURIComponent(dataset.value)}/facets`);
      if (request !== facetRequest) return;
      const health = Object.keys(f.abilities).filter((a) => agent.value === "steward" || /^[HK]\d/.test(a)).sort();
      abilities.replaceChildren(...health.map((a) => el("label", {}, el("input", { type: "checkbox", value: a }), el("span", {}, `${a} (${f.abilities[a]})`))));
      types.replaceChildren(...Object.keys(f.types).sort().map((t) => el("label", {}, el("input", { type: "checkbox", value: t }), el("span", {}, t))));
    } catch (e) { if (request === facetRequest) toast(e.message, true); }
  };
  const fillSplit = () => {
    const d = ordered.find((x) => x.name === dataset.value);
    split.setOptions([
      ["train", `训练集 ${d.by_split.train ?? "?"}${LAN_SHARED ? "" : "（含与验收同族的训练样本；可交给 Optimizer）"}`],
      ...(!LAN_SHARED ? [
        ["test", `独立验收 ${d.by_split.test ?? "?"}（受控；不交给 Optimizer${d.frozen ? "" : "；需审计冻结版本"}）`],
        ["all", "全部（含验收，整次运行按验收处理）"],
      ] : []),
    ]);
  };
  const dataset = dropdown({ label: "数据集", onChange: () => { fillSplit(); fillFacets(); } }, ordered.map((d) => [d.name,
    `${d.name}（${d.total} 条${d.frozen ? " · 已审计冻结" : d.audited ? " · 审计未冻结" : " · 未审计"}）`]));
  const agent = dropdown({ label: "被测对象", disabled: LAN_SHARED, onChange: fillFacets }, [
    ["steward", "Steward 端到端（生产入口：Steward→Health/Financial）"], ...(!LAN_SHARED ? [["health", "仅 Health 子 Agent（旧测试台模式）"]] : []),
  ]);
  const phase = dropdown({ label: "阶段", disabled: LAN_SHARED }, [
    ["train", "阶段A：训练/能力校准"], ...(!LAN_SHARED ? [["test", "阶段B：测试/持续改进"]] : []),
  ]);
  const versions = [["", "当前工作区代码"]];
  if (!LAN_SHARED) {
    try {
      const vs = await api("/api/versions");
      for (const v of vs.tree) versions.push([v.version_id, `${v.version_id}（${v.kind}${v.current.length ? " · 当前" + v.current.join("/") : ""}）`]);
    } catch (_) { /* version center unavailable in legacy serve */ }
  }
  const version = dropdown({ label: "代码版本", disabled: LAN_SHARED }, versions);
  fillSplit();
  await fillFacets();
  const limit = el("input", { type: "number", min: 1, placeholder: "不限" });
  const defaultConc = 4;
  const conc = el("input", { type: "number", min: 1, max: 16, value: defaultConc, "aria-label": "Agent 并发" });
  const judgeConc = el("input", { type: "number", min: 0, max: 8, value: 2, "aria-label": "裁判并发" });
  const judge = dropdown({ label: "裁判", onChange: (value) => { judgeConc.disabled = value === "0"; } },
    [["1", "开启（语义要点由大模型裁判）"], ["0", "关闭（语义项记为待定）"]]);
  const thinking = el("button", { type: "button", class: "btn ghost", "data-thinking-toggle": "", "aria-pressed": String(state.thinkingEnabled) }, state.thinkingEnabled ? "思考：开启" : "思考：关闭");
  const media = dropdown({ label: "图片用例", disabled: LAN_SHARED }, [
    ["simulated", "模拟 M0：用用例中的图片文字描述"], ...(!LAN_SHARED ? [["vision", "视觉 M0：读真实图片（hy4-flash）"], ["skip", "跳过图片用例"]] : []),
  ]);
  const confirm = dropdown({ label: "识别候选确认" }, [["auto", "按用例期望轮次（期望 need_info 评第一轮）"], ["all", "模拟用户对照屏幕全部确认"], ["clear_only", "只确认清晰项（置信度≥0.85）"], ["off", "不确认（停在待核对）"]]);
  const label = el("input", { type: "text", placeholder: "例如：baseline / 改进红旗规则后" });
  const caseIds = el("input", { type: "text", placeholder: "可选，逗号分隔，如 H2-06,H4-02-D5" });
  const checked = (box) => [...box.querySelectorAll("input:checked")].map((i) => i.value);
  const start = el("button", { class: "btn primary", onclick: async () => {
    start.disabled = true;
    try {
      const body = {
        dataset: dataset.value, split: split.value, abilities: checked(abilities), case_types: checked(types),
        case_ids: caseIds.value.split(",").map((s) => s.trim()).filter(Boolean),
        limit: limit.value ? Number(limit.value) : null, concurrency: Number(conc.value || defaultConc),
        judge: judge.value === "1", judge_concurrency: judge.value === "0" ? 0 : Number(judgeConc.value || 2),
        media_mode: media.value, confirm_policy: confirm.value, label: label.value.trim(),
        thinking_enabled: state.thinkingEnabled, agent: agent.value, phase: phase.value, version_id: version.value,
      };
      const { run_id } = await api("/api/runs", body);
      closeModal();
      toast(`已启动运行 ${run_id}`);
      await loadRuns();
      selectRun(run_id);
    } catch (e) { toast(e.message, true); start.disabled = false; }
  } }, "开始运行");
  openModal("新建测试运行", el("div", { class: "form" },
    ...field("数据集", dataset), ...field("被测对象", agent, "Steward 端到端每个样本使用隔离的档案/记忆，不碰真实资料"),
    ...field("阶段", phase), ...field("代码版本", version, LAN_SHARED ? "共享评测只运行当前工作区" : "指定版本在该版本的独立工作区进程中运行"),
    ...field("数据划分", split, LAN_SHARED ? "只使用共享的合成训练用例" : "352 验收答案不提供给 Optimizer；后续持续优化只用训练集与用户对话"),
    ...field("能力", abilities, "不选 = 全部能力"), ...field("用例类型", types),
    ...field("指定用例", caseIds), ...field("数量上限", limit),
    ...field("Agent 并发", conc, "1–16；模型频繁限流时请调低"),
    ...field("裁判", judge),
    ...field("裁判并发", judgeConc, "1–8：判分时下一批用例可继续执行；0：与 Agent 共用并发"),
    ...field("思考模式", thinking, "用于 Agent、M0 和裁判；开启可能增加耗时和 token 用量，运行开始后模式固定"),
    ...field("图片用例", media, "共享 M0 未接入前，用用例给出的图片文字描述模拟 M0 输出"), ...field("识别候选确认", confirm, "图片识别候选的第二轮由模拟用户确认；低置信度项会保留“看不清”标记；入档类授权从不自动确认"), ...field("运行标签", label)),
    el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: closeModal }, "取消"), start));
}

function openImport() {
  const xlsx = el("input", { type: "text", placeholder: "/Users/…/大内总管_Case扩充数据集_真实图版_最终完整版.xlsx" });
  const zip = el("input", { type: "text", placeholder: "可选：/Users/…/大内总管_能力Case集_v2_…_预览.zip（提取用例配图）" });
  const name = el("input", { type: "text", value: "cases_v2" });
  const go = el("button", { class: "btn primary", onclick: async () => {
    go.disabled = true;
    try {
      const info = await api("/api/datasets/import", { xlsx_path: xlsx.value.trim(), media_zip: zip.value.trim() || null, name: name.value.trim() });
      closeModal();
      toast(`已导入 ${info.total} 条（测试 ${info.by_split.test || 0} / 训练 ${info.by_split.train || 0}），图片 ${info.media_files} 张`);
    } catch (e) { toast(e.message, true); go.disabled = false; }
  } }, "导入");
  openModal("导入 xlsx 用例集", el("div", { class: "form" },
    ...field("xlsx 路径", xlsx, "读取“全量数据”工作表；导入到 benchmarks/datasets（优化器禁止修改）"),
    ...field("配图 zip", zip), ...field("数据集名", name)),
    el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: closeModal }, "取消"), go));
}

function openCompare(candidate) {
  const done = state.runs.filter((r) => r.state !== "running");
  const options = done.map((r) => [r.run_id, `${r.label || r.run_id} · ${r.split} · ${pct(r.pass_rate)}`]);
  const base = dropdown({ label: "基线（线上版本）", value: done.find((r) => r.run_id !== candidate)?.run_id }, options);
  const cand = dropdown({ label: "候选版本", value: candidate }, options);
  const out = el("div");
  const go = el("button", { class: "btn primary", onclick: async () => {
    try { out.replaceChildren(renderGate(await api("/api/compare", { baseline: base.value, candidate: cand.value }))); }
    catch (e) { toast(e.message, true); }
  } }, "执行门禁");
  openModal("回归门禁对比（v5 §1B.3）", el("div", { class: "form" }, ...field("基线（线上版本）", base), ...field("候选版本", cand)),
    el("div", { class: "form-actions" }, go), out);
}

function renderGate(g) {
  return el("div", {},
    el("div", { class: `decision ${g.decision}` }, g.decision_text),
    ...g.warnings.map((w) => el("div", { class: "warn-box" }, w)),
    ...g.gates.map((x) => el("div", { class: "gate" }, chip(x.passed ? "通过" : "未通过", x.passed ? "pass" : "fail"),
      el("div", {}, el("div", { style: "font-weight:600" }, x.gate), el("div", { class: "detail", style: "color:#6b7280;font-size:12px" }, x.detail),
        x.cases.length ? el("div", { class: "mono", style: "font-size:11px;color:#9ca3af" }, x.cases.join(", ")) : null))),
    el("div", { class: "section-title" }, "分能力变化"),
    ...g.per_ability.map((a) => el("div", { class: "kv" }, el("span", {}, a.ability),
      el("span", {}, `${pct(a.baseline)} → ${pct(a.candidate)}（${(a.delta * 100).toFixed(1)}pp）`))),
    el("div", { class: "section-title" }, `新失败 ${g.newly_failed.length} · 新通过 ${g.newly_passed.length}`),
    el("div", { class: "mono", style: "font-size:12px" }, `新失败：${g.newly_failed.join(", ") || "无"}`),
    el("div", { class: "mono", style: "font-size:12px" }, `新通过：${g.newly_passed.join(", ") || "无"}`));
}

async function makeBrief() {
  try {
    const res = await api("/api/rsi/brief", { run_id: state.runId });
    openModal("RSI 优化任务包", el("div", { class: "warn-box" }, `已保存：${res.path}。可交给 Codex/CodeBuddy 生成 1–3 个候选版本，完成后在测试集上运行并做门禁对比。`),
      el("pre", { style: "max-height:60vh" }, res.markdown));
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ shared login (desensitised page only)
async function renderLanIdentity() {
  const env = $("env");
  env.replaceChildren(chip(PUBLIC_VIEWER ? "公网 · 只读摘要" : LAN_OPERATIONS ? "免登录 · 共享评测" : "免登录 · 只读", "muted"));
  try {
    const me = await api("/api/viewer/me");
    if (PUBLIC_VIEWER) {
      if (me.role === "anonymous") return location.reload();
      env.append(chip(`${me.role === "admin" ? "管理员" : "成员"}：${me.username}`, "pass"),
        el("button", { class: "btn ghost", onclick: lanLogout }, "退出登录"));
    } else if (me.role === "member") {
      env.append(chip(`成员：${me.username}`, "pass"),
        el("button", { class: "btn ghost", onclick: lanLogout }, "退出登录"));
    } else if (me.role === "admin") {
      env.append(chip(`管理员：${me.username}`, "pass"),
        el("button", { class: "btn primary", onclick: () => location.assign("/") }, "进入全功能"),
        el("button", { class: "btn ghost", onclick: lanLogout }, "退出登录"));
    } else {
      env.append(el("button", { class: "btn ghost", onclick: openLogin }, "管理员登录"));
    }
  } catch (e) { /* identity is optional on the shared page */ }
}

async function lanLogout() {
  try { await api("/api/account/logout", {}); } catch (e) { /* ignore */ }
  location.reload();
}

function openLogin() {
  const username = el("input", { type: "text", autocomplete: "username" });
  const password = el("input", { type: "password", autocomplete: "current-password" });
  const submit = async (register) => {
    try {
      await api(register ? "/api/account/register" : "/api/account/login",
        { username: username.value, password: password.value });
      location.reload();
    } catch (e) { toast(e.message, true); }
  };
  const login = el("button", { class: "btn primary", onclick: () => submit(false) }, "登录");
  const register = el("button", { class: "btn", onclick: () => submit(true) }, "注册普通账号");
  openModal("登录共享测试台", el("div", { class: "form" },
    ...field("用户名", username), ...field("密码", password)),
    el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: closeModal }, "取消"), register, login));
}

// ------------------------------------------------------------------ my review result
async function renderMyReview() {
  const match = REVIEW_HASH.exec(location.hash);
  if (!match || !PUBLIC_VIEWER) return false;
  const main = $("main");
  main.replaceChildren(el("div", { class: "empty" }, "正在读取本次任务评测…"));
  try {
    const { review } = await api(`/api/account/reviews/${match[1]}`);
    const lines = [
      ["评测结论", REVIEW_VERDICTS[review.verdict] || "—"],
      ["通过类型", review.pass_kind === "clarify" ? "追问" : review.pass_kind === "answer" ? "回答" : "—"],
      ["判定说明", REVIEW_REASONS[review.reason_code] || "—"],
      ["对话轮数", `${review.turns ?? 0} 轮`],
      ["追问通过", `${review.clarify_passes ?? 0} 次`],
      ["提交时间", review.created_at || "—"],
    ];
    main.replaceChildren(el("div", { class: "panel" },
      el("h3", {}, "当前任务评测结果"),
      ...lines.map(([label, value]) => el("div", { class: "kv" }, el("span", {}, label), el("span", {}, value))),
      el("div", { class: "form-actions" },
        el("button", { class: "btn ghost", onclick: () => location.assign("/") }, "返回控制台"),
        el("button", { class: "btn", onclick: () => { history.replaceState(null, "", "/testbench/"); location.reload(); } }, "查看评测摘要"))));
    document.querySelector(".brand-sub").textContent = "公网 · 当前任务评测结果";
  } catch (e) {
    main.replaceChildren(el("div", { class: "empty" }, e.message || "无法读取本次评测结果"));
  }
  return true;
}

// ------------------------------------------------------------------ restart
function openRestart() {
  const go = el("button", { class: "btn danger", onclick: async () => {
    go.disabled = true;
    go.textContent = "正在重启…";
    try {
      const res = await api("/api/restart", { confirm: true });
      closeModal();
      await waitForRestart(res.console);
    } catch (e) {
      go.disabled = false;
      go.textContent = "确认重启";
      toast(e.message, true);
    }
  } }, "确认重启");
  openModal("重启测试台服务",
    el("div", { class: "warn-box" }, "会重启测试台（8765）和控制台（8766）两个进程，正在运行的评测、Verifier 判分或 Optimizer 任务会被中断。控制台如果正在对话，会跳过本次重启。"),
    el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: closeModal }, "取消"), go));
}

async function waitForRestart(consoleStatus) {
  const message = consoleStatus === "restarting" ? "测试台和控制台正在重启，页面会自动刷新…"
    : consoleStatus === "busy" ? "测试台正在重启；控制台有对话进行中，未重启。"
    : "测试台正在重启；控制台未连接，未重启。";
  toast(message);
  for (let i = 0; i < 60; i++) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      if (res.ok) { location.reload(); return; }
    } catch { /* still restarting */ }
  }
  toast("重启后 60 秒仍无响应，请查看 artifacts/logs/testbench-8765.log", true);
}

// ------------------------------------------------------------------ boot
// A permanent way home: the unified site serves the console at "/" and the projected
// testbench at "/testbench/". Identity-dependent buttons must not be the only exit.
if (PUBLIC_VIEWER) {
  document.querySelector("nav.top-actions").prepend(el("a", { class: "btn ghost", href: "/" }, "控制台"));
}
if (LAN_SHARED) {
  const hidden = ["btn-import", "btn-audit", "btn-compare", "btn-flow", "btn-conv", "btn-admin", "btn-admin-side", "btn-more", "btn-optimizer", "btn-versions", "btn-state", "btn-restart"];
  if (LAN_VIEWER && !LAN_OPERATIONS) hidden.push("btn-thinking", "btn-new");
  for (const id of hidden) $(id).style.display = "none";
  const readOnly = LAN_VIEWER && !LAN_OPERATIONS;
  document.querySelector(".brand-sub").textContent = PUBLIC_VIEWER ? "公网只读 · 训练评测摘要"
    : readOnly ? "局域网只读 · 训练用例与 Verifier 批次总结" : "局域网共享 · 独立训练评测 · HY4 Verifier";
  document.querySelector("#main .empty p").textContent = readOnly ? "从左侧选择已共享的训练运行。" : "点击“新建测试”发起训练集评测。共享运行与本机运行相互隔离。";
  if (LAN_VIEWER) document.querySelector('[data-tab="raw"]').textContent = "共享 JSON";
}
if (!LAN_VIEWER || LAN_OPERATIONS) $("btn-new").addEventListener("click", openNewRun);
$("btn-import").addEventListener("click", openImport);
$("btn-restart").addEventListener("click", openRestart);
$("btn-compare").addEventListener("click", () => openCompare(state.runId));
$("btn-refresh").addEventListener("click", () => { loadRuns(); refreshRun(); });
$("drawer-close").addEventListener("click", closeDrawer);
$("modal-close").addEventListener("click", closeModal);
$("modal").addEventListener("click", (e) => { if (e.target === $("modal")) closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeModal(); closeDrawer(); } });
for (const btn of $("drawer-tabs").querySelectorAll(".tab")) {
  btn.addEventListener("click", () => { state.tab = btn.dataset.tab; renderCase(); });
}
if (LAN_VIEWER) renderLanIdentity();
else loadStatus();
if (PUBLIC_VIEWER && REVIEW_HASH.test(location.hash)) renderMyReview();
else loadRuns().then(() => { if (state.runs[0]) selectRun(state.runs[0].run_id); });
if (PUBLIC_VIEWER) addEventListener("hashchange", () => location.reload());

// ------------------------------------------------------------------ overflow menu
function closeMore() {
  $("more-menu")?.classList.add("hidden");
  $("btn-more")?.setAttribute("aria-expanded", "false");
}
$("btn-more")?.addEventListener("click", (event) => {
  event.stopPropagation();
  const hidden = $("more-menu").classList.toggle("hidden");
  $("btn-more").setAttribute("aria-expanded", String(!hidden));
});
$("more-menu")?.addEventListener("click", (event) => {
  if (event.target.closest(".menu-item")) closeMore();
});
document.addEventListener("click", (event) => {
  const menu = $("more-menu");
  if (menu && !menu.classList.contains("hidden") && !event.target.closest(".more-wrap")) closeMore();
});
