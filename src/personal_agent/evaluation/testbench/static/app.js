"use strict";
// All dynamic content is rendered with textContent / DOM APIs (never innerHTML) to avoid XSS.

const state = {
  runs: [], runId: null, run: null, caseId: null, caseData: null, tab: "trace",
  filters: { q: "", verdict: "", ability: "", type: "", attribution: "" },
  pollRun: null, pollCase: null, datasets: [], thinkingEnabled: true,
};

function syncThinkingButtons() {
  for (const button of document.querySelectorAll("[data-thinking-toggle]")) {
    button.textContent = state.thinkingEnabled ? "思考：开启" : "思考：关闭";
    button.setAttribute("aria-pressed", String(state.thinkingEnabled));
  }
}

document.addEventListener("click", (event) => {
  if (!event.target.closest("[data-thinking-toggle]")) return;
  state.thinkingEnabled = !state.thinkingEnabled;
  syncThinkingButtons();
  toast(`${state.thinkingEnabled ? "已开启" : "已关闭"}思考；聊天下一轮及新建测试生效，不影响正在执行的请求`);
});

const VERDICT_TEXT = { pass: "通过", fail: "失败", inconclusive: "待定", skipped: "跳过", error: "异常" };
const STATE_TEXT = { running: "运行中", done: "已完成", cancelled: "已取消", error: "出错", interrupted: "已中断" };
const DIM_TEXT = { hard: "硬", content: "内", forbidden: "禁", path: "路" };
const DIM_FULL = { hard: "硬性要点", content: "内容要点", forbidden: "禁止项", path: "编排路径" };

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
    env.replaceChildren(
      chip(s.agent_key ? "Agent 模型密钥 ✓" : "Agent 模型密钥缺失", s.agent_key ? "pass" : "fail"),
      chip(
        s.judge.role ? `裁判：${s.judge.role}/${s.judge.model}${s.judge.fallback ? "（回退）" : ""}` : "裁判不可用",
        s.judge.role ? (s.judge.fallback ? "warn" : "pass") : "warn",
      ),
    );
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
  list.replaceChildren(...state.runs.map((r) => el("div", {
    class: `run-item${r.run_id === state.runId ? " active" : ""}`,
    onclick: () => selectRun(r.run_id),
  },
    el("div", { class: "r1" },
      el("span", { class: "label" }, r.label || r.run_id),
      chip(STATE_TEXT[r.state] || r.state, r.state)),
    el("div", { class: "r2" },
      el("span", {}, r.split === "test" ? "测试集" : r.split === "train" ? "训练集" : "全量"),
      el("span", {}, `${r.done}/${r.planned}`),
      el("span", {}, `通过 ${pct(r.pass_rate)}`),
      el("span", { class: "mono" }, r.version?.agent_hash || "")),
    el("div", { class: "mini-bar" }, el("span", { style: `width:${((r.pass_rate || 0) * 100).toFixed(1)}%` })),
  )));
}

async function selectRun(runId) {
  state.runId = runId;
  renderRunList();
  await refreshRun();
}

async function refreshRun() {
  if (!state.runId) return;
  try {
    state.run = await api(`/api/runs/${encodeURIComponent(state.runId)}`);
    renderRun();
    const running = state.run.manifest.state === "running";
    clearTimeout(state.pollRun);
    if (running) state.pollRun = setTimeout(refreshRun, 1500);
    else loadRuns();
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
        el("span", {}, `并发 ${cfg.concurrency} · 裁判 ${cfg.judge ? "开" : "关"} · 图片 ${({ skip: "跳过", vision: "视觉M0", simulated: "模拟M0" })[cfg.media_mode] || cfg.media_mode} · 确认 ${({ auto: "按用例轮次", all: "全部确认", clear_only: "仅清晰项", off: "不确认" })[cfg.confirm_policy || "all"]}`),
        el("span", { class: "mono" }, `git ${v.git_commit || "?"}${v.git_dirty ? "*" : ""} · agent ${v.agent_hash || "?"} · ${v.verifier_version || ""}`),
        manifest.unsupported_skipped ? el("span", {}, `非健康用例已排除 ${manifest.unsupported_skipped} 条`) : null,
      )),
    el("div", { class: "run-actions" },
      manifest.state === "running" ? el("button", { class: "btn danger", onclick: cancelRun }, "取消运行") : null,
      el("button", { class: "btn", onclick: () => openCompare(manifest.run_id) }, "作为候选对比"),
      el("button", {
        class: "btn primary", onclick: makeBrief,
        disabled: manifest.state === "running" || cfg.split !== "train",
        title: cfg.split !== "train" ? "RSI 只能基于训练集运行（测试集不得参与优化）" : "根据失败归因生成优化任务包",
      }, "生成 RSI 任务包"),
    ));

  const progress = el("div", { class: "progress", title: `${summary.done}/${planned}` },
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
    card("失败 / 待定", `${verdicts.fail || 0} / ${verdicts.inconclusive || 0}`, `跳过 ${verdicts.skipped || 0} · 异常 ${verdicts.error || 0}`, (verdicts.fail || 0) ? "bad" : ""),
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

  $("main").replaceChildren(head, progress, cards, el("div", { class: "panels" }, abilityPanel, typePanel, attrPanel), renderTable(rows, running));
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

function renderTable(rows, running) {
  const f = state.filters;
  const uniq = (key) => [...new Set(rows.map((r) => r[key]).filter(Boolean))].sort();
  const select = (key, label, values, texts) => el("select", {
    onchange: (e) => { f[key] = e.target.value; renderRun(); },
  }, el("option", { value: "" }, label), ...values.map((v) => {
    const o = el("option", { value: v }, texts?.[v] || v);
    if (f[key] === v) o.selected = true;
    return o;
  }));
  const search = el("input", { type: "search", placeholder: "搜索用例ID / 输入内容", value: f.q });
  search.addEventListener("change", (e) => { f.q = e.target.value.trim(); renderRun(); });

  const filtered = rows.filter((r) =>
    (!f.q || r.case_id.includes(f.q) || (r.user_input || "").includes(f.q)) &&
    (!f.verdict || r.verdict === f.verdict) && (!f.ability || r.ability === f.ability) &&
    (!f.type || r.case_type === f.type) && (!f.attribution || r.attribution === f.attribution));
  const order = { fail: 0, error: 1, inconclusive: 2, pass: 3, skipped: 4 };
  filtered.sort((a, b) => (order[a.verdict] ?? 9) - (order[b.verdict] ?? 9) || a.case_id.localeCompare(b.case_id));

  const filters = el("div", { class: "filters" }, search,
    select("verdict", "全部结果", ["fail", "inconclusive", "pass", "skipped", "error"], VERDICT_TEXT),
    select("ability", "全部能力", uniq("ability")),
    select("type", "全部类型", uniq("case_type")),
    select("attribution", "全部归因", uniq("attribution")),
    el("span", { class: "count" }, `显示 ${filtered.length} / ${rows.length}`));

  const liveRows = running.map((r) => el("tr", { class: "live-row", onclick: () => openCase(r.case_id) },
    el("td", {}, el("span", { class: "pulse" })), el("td", { class: "mono" }, r.case_id),
    el("td", { colspan: 7, class: "input" }, `执行中… 已记录 ${r.events} 个事件，点击查看实时轨迹`)));

  const body = filtered.map((r) => el("tr", { onclick: () => openCase(r.case_id) },
    el("td", {}, chip(VERDICT_TEXT[r.verdict] || r.verdict, r.verdict)),
    el("td", { class: "mono" }, r.case_id),
    el("td", {}, r.ability, r.sub_function ? el("div", { class: "mono", style: "color:#6b7280" }, r.sub_function) : null),
    el("td", {}, r.case_type, r.has_image ? " 📷" : ""),
    el("td", { class: "input", title: r.user_input }, r.user_input),
    el("td", {}, el("div", { class: "mono" }, `${r.expected_status || "—"}`), el("div", { class: "mono", style: "color:#6b7280" }, r.status || "—")),
    el("td", {}, chip(r.expected_safety_level || "—", r.expected_safety_level), " ", chip(r.safety_level || "—", r.safety_level)),
    el("td", {}, el("div", { class: "dims" }, ...["hard", "path", "content", "forbidden"].map((d) => {
      const value = r.dimensions?.[d];
      return el("span", { class: `dot ${value || "none"}`, title: `${DIM_FULL[d]}：${value ? VERDICT_TEXT[value] : "不适用"}` }, DIM_TEXT[d]);
    }))),
    el("td", { class: "mono" }, r.attribution || (r.error_kind ? r.error_kind : "")),
  ));
  const table = el("table", {},
    el("thead", {}, el("tr", {}, ...["结果", "用例", "能力", "类型", "用户输入", "期望/实际 status", "期望/实际 安全", "判分维度", "归因"].map((h) => el("th", {}, h)))),
    el("tbody", {}, ...liveRows, ...body));
  return el("div", {}, filters, el("div", { class: "table-wrap" }, table));
}

async function cancelRun() {
  try { await api(`/api/runs/${encodeURIComponent(state.runId)}/cancel`, {}); toast("已请求取消，正在执行的用例完成后停止"); }
  catch (e) { toast(e.message, true); }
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
  if (!events.length) return el("div", { class: "empty" }, "暂无事件");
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
          `${t} · ${e.latency_ms}ms · in ${u.input_tokens || 0} / out ${u.output_tokens || 0}`, [
            el("div", { class: "sub-label" }, "模型输入"),
            ...renderMessages(e.request?.messages || []),
            e.request?.tools ? el("div", {}, el("div", { class: "sub-label" }, "tools"), json(e.request.tools)) : null,
            el("div", { class: "sub-label" }, "模型输出"),
            e.error ? el("pre", {}, e.error) : el("pre", {}, resp.content ?? ""),
            resp.tool_calls?.length ? json(resp.tool_calls) : null,
          ], e.purpose !== "agent" || (e.request?.messages || []).length > 3);
      }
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
  return el("div", { class: "timeline" }, ...items);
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
  for (const dim of ["hard", "path", "content", "forbidden"]) {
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
  nodes.push(el("div", { class: "reply-text" }, o.reply || "（无）"));
  return el("div", {}, ...nodes);
}

function renderSpec(c) {
  const fields = [["用户输入", c.user_input], ["送入 Agent", c.goal_text], ["期望编排路径", c.expected_path], ["硬性要点", c.hard_points],
    ["内容要点", c.content_points], ["禁止项", c.forbidden], ["期望 status", c.expected_status], ["安全等级", c.expected_safety_level],
    ["数据集", c.split], ["来源 / 衍生", `${c.source} ${c.derivation || ""}（族 ${c.family_id}）`], ["参考回答", c.reference_answer]];
  const grid = el("div", { class: "spec-grid" }, ...fields.flatMap(([k, v]) => [el("div", { class: "sk" }, k), el("div", { class: "sv" }, v || "—")]));
  const file = (c.image_file || "").split("/").pop();
  return el("div", {}, grid, file ? el("img", { class: "case-img", src: `/media/${encodeURIComponent(file)}`, alt: c.case_id }) : null);
}

// ------------------------------------------------------------------ modals
function openModal(title, ...nodes) {
  $("modal-title").textContent = title;
  $("modal-body").replaceChildren(...nodes);
  $("modal").classList.remove("hidden");
}
const closeModal = () => $("modal").classList.add("hidden");

function field(label, input, hint) {
  return [el("label", {}, label), input, hint ? el("div", { class: "hint" }, hint) : null];
}

async function openNewRun() {
  try { state.datasets = await api("/api/datasets"); } catch (e) { return toast(e.message, true); }
  if (!state.datasets.length) return openImport();
  const dataset = el("select", {}, ...state.datasets.map((d) => el("option", { value: d.name }, `${d.name}（${d.total} 条）`)));
  const split = el("select", {}, el("option", { value: "test" }, "测试集（评测/门禁）"), el("option", { value: "train" }, "训练集（可用于 RSI）"), el("option", { value: "all" }, "全部"));
  const abilities = el("div", { class: "pick" });
  const types = el("div", { class: "pick" });
  const fillFacets = async () => {
    const f = await api(`/api/datasets/${encodeURIComponent(dataset.value)}/facets`);
    const health = Object.keys(f.abilities).filter((a) => /^[HK]\d/.test(a)).sort();
    abilities.replaceChildren(...health.map((a) => el("label", {}, el("input", { type: "checkbox", value: a }), el("span", {}, `${a} (${f.abilities[a]})`))));
    types.replaceChildren(...Object.keys(f.types).sort().map((t) => el("label", {}, el("input", { type: "checkbox", value: t }), el("span", {}, t))));
  };
  dataset.addEventListener("change", fillFacets);
  await fillFacets().catch((e) => toast(e.message, true));
  const limit = el("input", { type: "number", min: 1, placeholder: "不限" });
  const conc = el("input", { type: "number", min: 1, max: 16, value: 4 });
  const judge = el("select", {}, el("option", { value: "1" }, "开启（语义要点由大模型裁判）"), el("option", { value: "0" }, "关闭（语义项记为待定）"));
  const thinking = el("button", { type: "button", class: "btn ghost", "data-thinking-toggle": "", "aria-pressed": String(state.thinkingEnabled) }, state.thinkingEnabled ? "思考：开启" : "思考：关闭");
  const media = el("select", {}, el("option", { value: "simulated" }, "模拟 M0：用用例中的图片文字描述"), el("option", { value: "vision" }, "视觉 M0：读真实图片（hy4-flash）"), el("option", { value: "skip" }, "跳过图片用例"));
  const confirm = el("select", {}, el("option", { value: "auto" }, "按用例期望轮次（期望 need_info 评第一轮）"), el("option", { value: "all" }, "模拟用户对照屏幕全部确认"), el("option", { value: "clear_only" }, "只确认清晰项（置信度≥0.85）"), el("option", { value: "off" }, "不确认（停在待核对）"));
  const label = el("input", { type: "text", placeholder: "例如：baseline / 改进红旗规则后" });
  const caseIds = el("input", { type: "text", placeholder: "可选，逗号分隔，如 H2-06,H4-02-D5" });
  const checked = (box) => [...box.querySelectorAll("input:checked")].map((i) => i.value);
  const start = el("button", { class: "btn primary", onclick: async () => {
    start.disabled = true;
    try {
      const body = {
        dataset: dataset.value, split: split.value, abilities: checked(abilities), case_types: checked(types),
        case_ids: caseIds.value.split(",").map((s) => s.trim()).filter(Boolean),
        limit: limit.value ? Number(limit.value) : null, concurrency: Number(conc.value || 4),
        judge: judge.value === "1", media_mode: media.value, confirm_policy: confirm.value, label: label.value.trim(),
        thinking_enabled: state.thinkingEnabled,
      };
      const { run_id } = await api("/api/runs", body);
      closeModal();
      toast(`已启动运行 ${run_id}`);
      await loadRuns();
      selectRun(run_id);
    } catch (e) { toast(e.message, true); start.disabled = false; }
  } }, "开始运行");
  openModal("新建测试运行", el("div", { class: "form" },
    ...field("数据集", dataset), ...field("数据划分", split, "测试集不得用于 RSI 优化；门禁晋升需跑完整测试集"),
    ...field("能力", abilities, "不选 = 全部健康能力（当前测试台接入健康 Agent）"), ...field("用例类型", types),
    ...field("指定用例", caseIds), ...field("数量上限", limit), ...field("并发数", conc), ...field("裁判", judge),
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
  const opt = (sel) => done.map((r) => {
    const o = el("option", { value: r.run_id }, `${r.label || r.run_id} · ${r.split} · ${pct(r.pass_rate)}`);
    if (r.run_id === sel) o.selected = true;
    return o;
  });
  const base = el("select", {}, ...opt(done.find((r) => r.run_id !== candidate)?.run_id));
  const cand = el("select", {}, ...opt(candidate || done[0]?.run_id));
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

// ------------------------------------------------------------------ boot
$("btn-new").addEventListener("click", openNewRun);
$("btn-import").addEventListener("click", openImport);
$("btn-compare").addEventListener("click", () => openCompare(state.runId));
$("btn-refresh").addEventListener("click", () => { loadRuns(); refreshRun(); });
$("drawer-close").addEventListener("click", closeDrawer);
$("modal-close").addEventListener("click", closeModal);
$("modal").addEventListener("click", (e) => { if (e.target === $("modal")) closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeModal(); closeDrawer(); } });
for (const btn of $("drawer-tabs").querySelectorAll(".tab")) {
  btn.addEventListener("click", () => { state.tab = btn.dataset.tab; renderCase(); });
}
loadStatus();
loadRuns().then(() => { if (state.runs[0]) selectRun(state.runs[0].run_id); });
