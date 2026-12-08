"use strict";
// 用户对话审定：真实对话 → Verify → 人工改判 → 迭代目标 → Optimizer → 看 diff 决定。
// 复用 app.js 的 el / api / toast / openModal，和 rsi.js 的 openTask / openDecision / openVersions。
const ADMIN = (() => {
  const MODULES = [
    ["steward", "总管路由/汇总"], ["health", "健康能力"], ["financial", "金融能力"],
    ["collaboration", "跨域协作"], ["safety", "安全边界"], ["interface", "界面/追问卡片"],
    ["clarification", "追问"], ["memory", "记忆与档案"], ["expression", "表达"],
    ["infra", "基础设施"], ["data", "数据集"], ["unknown", "未能定位"],
  ];
  const VERDICT = { pass: ["通过", "pass"], fail: ["未通过", "fail"], inconclusive: ["待定", "warn"] };
  const st = { people: [], reviews: [], pointers: {}, picked: new Set(), review: null, clusters: [], poll: null, taskId: null, auto: null, sig: "", reviewSig: "" };

  function show() {
    $("admin-panel").classList.remove("hidden");
    $("btn-admin").setAttribute("aria-expanded", "true");
    load();
    clearInterval(st.auto);
    st.auto = setInterval(load, 6000);  // chats land here while the panel is open
  }

  function hide() {
    clearTimeout(st.poll); st.poll = null;
    clearInterval(st.auto); st.auto = null;
    $("admin-panel").classList.add("hidden");
    $("btn-admin").setAttribute("aria-expanded", "false");
  }

  async function load() {
    try {
      const d = await api("/api/admin/conversations");
      st.people = d.people || []; st.reviews = d.reviews || []; st.pointers = d.pointers || {};
      const sig = JSON.stringify(st.people);
      if (sig !== st.sig) { st.sig = sig; renderLeft(); }
      const reviewSig = JSON.stringify(st.reviews);
      if (reviewSig !== st.reviewSig) { st.reviewSig = reviewSig; renderReviewList(); }
      updateCount();
      if (!st.review) renderWelcome();
    } catch (e) {
      $("admin-left").replaceChildren(el("div", { class: "empty-note" }, e.message));
      $("admin-count").textContent = "读取失败";
    }
  }

  function updateCount() {
    const total = st.people.reduce((n, p) => n + p.sessions.reduce((m, s) => m + s.units.length, 0), 0);
    $("admin-count").textContent = `共 ${total} 个问题 · 已选 ${st.picked.size}`;
    const badge = $("admin-badge");
    if (badge && st.people.length) badge.textContent = total;
  }

  async function refreshBadge() {
    try {
      let units;
      try {
        units = (await api("/api/admin/count")).units;
      } catch (_) {  // older server: derive the count from the full list
        const d = await api("/api/admin/conversations");
        units = (d.people || []).reduce((n, p) => n + p.sessions.reduce((m, s) => m + s.units.length, 0), 0);
      }
      const badge = $("admin-badge");
      if (badge) badge.textContent = units;
    } catch (_) { /* the panel reports the error when opened */ }
  }

  // ---------------------------------------------------------------- 左栏：对话
  function renderLeft() {
    const nodes = [el("div", { class: "admin-actions" },
      el("button", { class: "btn primary mini", onclick: startReview }, "Verify 选中"),
      el("button", { class: "btn mini", onclick: () => pickAll(true) }, "全选"),
      el("button", { class: "btn mini", onclick: () => pickAll(false) }, "清空"))];
    if (!st.people.length) {
      nodes.push(el("div", { class: "empty-note" },
        "还没有记录到对话。控制台（8766）和局域网账号的每次提问都会写进加密对话日志；"
        + "聊天后这里每 6 秒自动刷新，也可以点右上角「刷新」。"));
    }
    for (const person of st.people) {
      nodes.push(el("div", { class: "admin-person" },
        el("strong", {}, person.label),
        chip(person.source === "account" ? "局域网账号" : "本机控制台", "muted"),
        el("button", { class: "btn mini", onclick: () => pickPerson(person) }, "选此人")));
      for (const session of person.sessions) {
        const when = (session.units[0] || {}).updated_at || "";
        nodes.push(el("div", { class: "admin-session" },
          `${when.slice(5, 16).replace("T", " ")} · ${session.units.length} 个问题`));
        for (const unit of session.units) {
          const box = el("input", { type: "checkbox" });
          box.checked = st.picked.has(unit.unit_id);
          const row = el("label", { class: `admin-unit${box.checked ? " picked" : ""}` }, box,
            el("span", { class: "admin-unit-text" }, unit.first || "（空）"),
            el("span", { class: "small muted" },
              `${unit.turns} 轮 · ${unit.status || "—"} · ${(unit.updated_at || "").slice(11, 16)}`));
          box.addEventListener("change", () => {
            if (box.checked) st.picked.add(unit.unit_id); else st.picked.delete(unit.unit_id);
            row.classList.toggle("picked", box.checked);
            updateCount();
          });
          nodes.push(row);
        }
      }
    }
    $("admin-left").replaceChildren(...nodes);
  }

  function pickAll(on) {
    st.picked.clear();
    if (on) for (const p of st.people) for (const s of p.sessions) for (const u of s.units) st.picked.add(u.unit_id);
    renderLeft();
    updateCount();
  }

  function pickPerson(person) {
    for (const s of person.sessions) for (const u of s.units) st.picked.add(u.unit_id);
    renderLeft();
    updateCount();
  }

  async function startReview() {
    if (!st.picked.size) return toast("请先勾选要审定的问题", true);
    try {
      const d = await api("/api/admin/reviews", { unit_ids: [...st.picked] });
      toast(`已建立审定单 ${d.review_id}，正在逐条判分`);
      st.clusters = []; st.taskId = null;
      openReview(d.review_id);
      load();
    } catch (e) { toast(e.message, true); }
  }

  function renderReviewList() {
    const rows = st.reviews.map((r) => el("button", {
      class: `btn mini${st.review && st.review.review_id === r.review_id ? " primary" : ""}`,
      onclick: () => { st.clusters = []; st.taskId = null; openReview(r.review_id); },
    }, `${r.review_id} · ${(r.unit_ids || []).length} 条 · ${r.state}`));
    $("admin-reviews").replaceChildren(...(rows.length ? rows : [el("span", { class: "small muted" }, "还没有审定单")]));
  }

  // ---------------------------------------------------------------- 中栏：审定
  async function openReview(reviewId) {
    try { st.review = await api(`/api/admin/reviews/${encodeURIComponent(reviewId)}`); }
    catch (e) { return toast(e.message, true); }
    renderReviewList();
    renderReview();
    if (st.review.state === "judging") setTimeout(() => openReview(reviewId), 3000);
  }

  function renderWelcome() {
    $("admin-mid").replaceChildren(el("div", { class: "admin-card" },
      el("div", { class: "section-title" }, "人工审定怎么走"),
      el("ol", { class: "admin-steps" },
        el("li", {}, "左栏勾选真实对话。一个问题的追问补答已经合并在一起，换题才会分开。"),
        el("li", {}, "点「Verify 选中」，逐条看机器结论和理由；可以改判、改责任模块、写备注、决定是否纳入。"),
        el("li", {}, "生成问题簇，写清楚希望怎么改，先「预览发给 Optimizer 的内容」。"),
        el("li", {}, "Optimizer 改完会跑自动测试，并把选中的对话在父版本与候选版本上各重放一遍；"
          + "退化会拦住实验版，切版本仍要你看过 diff 再确认。")),
      el("div", { class: "small muted" },
        "页面每 6 秒自动刷新，刚聊完的内容会自动出现在左栏；也可以点右上角「刷新」。")));
    renderRight();
  }

  function renderReview() {
    const r = st.review;
    const counts = r.verdict_counts || {};
    const head = el("div", { class: "admin-card-head" },
      el("strong", {}, `审定单 ${r.review_id}`),
      chip(`通过 ${counts.pass || 0}`, "pass"),
      chip(`未通过 ${counts.fail || 0}`, "fail"),
      chip(`待定 ${counts.inconclusive || 0}`, "warn"),
      r.state === "judging" ? chip("判分中…", "warn") : null);
    $("admin-mid").replaceChildren(head, ...(r.units || []).map(unitCard), targetBox());
    renderRight();
  }

  function unitCard(unit) {
    const [text, tone] = VERDICT[unit.verdict] || VERDICT.inconclusive;
    const human = unit.human || {};
    const note = el("input", { type: "text", maxlength: 300, placeholder: "改判或备注的理由（会随证据交给 Optimizer）" });
    note.value = human.note || "";
    const machineModule = (unit.machine || {}).primary_attribution || "";
    const machineLabel = (MODULES.find(([key]) => key === machineModule) || [])[1] || machineModule;
    const module = el("select", {});
    module.append(el("option", { value: "" },
      machineLabel ? `沿用判分结论（${machineLabel}）` : "责任模块（沿用判分结论）"));
    for (const [key, label] of MODULES) {
      const option = el("option", { value: key }, label);
      option.selected = human.module === key;
      module.append(option);
    }
    const include = el("input", { type: "checkbox" });
    include.checked = human.include !== false;
    let verdict = human.verdict || "";
    const save = async (next) => {
      if (next !== undefined) verdict = next;
      try {
        await api(`/api/admin/reviews/${st.review.review_id}/units/${unit.unit_id}`,
          { verdict: verdict || null, module: module.value || null, note: note.value.trim(), include: include.checked });
        toast("已保存人工结论");
        openReview(st.review.review_id);
      } catch (e) { toast(e.message, true); }
    };
    const items = (unit.items || []).map((i) => el("div", { class: "admin-item" },
      el("span", { class: i.passed ? "ok" : "bad" }, i.passed ? "✓" : "✗"),
      el("span", {}, i.label),
      el("span", { class: "small muted" }, i.reason || "")));
    const chain = ((unit.outcomes || []).slice(-1)[0] || {}).call_chain || [];
    const overruled = unit.machine_verdict && human.verdict && human.verdict !== unit.machine_verdict;
    return el("div", { class: `admin-card verdict-${unit.verdict}` },
      el("div", { class: "admin-card-head" }, chip(text, tone), el("strong", {}, unit.headline || ""),
        overruled ? chip(`判分原为${(VERDICT[unit.machine_verdict] || ["待定"])[0]}`, "muted") : null,
        el("span", { class: "small muted mono" }, unit.unit_id)),
      el("div", { class: "admin-quote" }, (unit.brief || {}).first || ""),
      unit.cause ? el("div", { class: "small" }, `判分理由：${unit.cause}`) : null,
      ...items,
      el("details", {}, el("summary", { class: "small" }, "对话原文"),
        ...(unit.turns || []).map((t) => el("div", { class: "small" },
          `${t.role === "user" ? "用户" : "总管"}：${t.text || ""}`))),
      (unit.tables || []).length ? el("details", { open: "" },
        el("summary", { class: "small" }, `数据表（${unit.tables.length}，Agent 当轮实际输出）`),
        ...unit.tables.map(tableNode)) : null,
      el("details", { class: "chain-box" },
        el("summary", { class: "small" }, `调用链（${chain.length} 步，判分看到的就是这份）`),
        el("div", { class: "chain-summary" }, chainSummary(chain)),
        el("div", { class: "chain" }, ...chain.map(chainRow))),
      el("div", { class: "admin-controls" },
        el("button", { class: "btn mini", onclick: () => save("pass") }, "判为通过"),
        el("button", { class: "btn mini", onclick: () => save("fail") }, "判为未通过"),
        module, note,
        el("label", { class: "small" }, include, " 纳入本次优化"),
        el("button", { class: "btn primary mini", onclick: () => save(undefined) }, "保存")));
  }

  function tableNode(table) {
    const cols = table.columns || [];
    return el("div", { class: "admin-table" },
      el("div", { class: "sub-label" }, table.title || ""),
      el("div", { class: "table-scroll" }, el("table", {},
        el("thead", {}, el("tr", {}, ...cols.map((c) => el("th", {}, c.label || c.key)))),
        el("tbody", {}, ...(table.rows || []).map((row) => el("tr", {},
          ...cols.map((c) => el("td", {}, row[c.key] ?? "—"))))))));
  }

  const EVENT_TEXT = {
    intent_parsed: "路由意图", agent_handoff: "交给子 Agent", agent_started: "Agent 开始",
    agent_finished: "Agent 结束", plan_created: "生成计划", todo_updated: "更新清单",
    step_finished: "步骤完成", task_finished: "任务完成", model_request: "模型请求",
    model_response: "模型返回", reflection_summary: "反思", market_data_loaded: "行情加载",
    market_computed: "行情计算", memory_rejected: "记忆被拒绝", memory_write_failed: "记忆写入失败",
    memory_unavailable: "记忆不可用", turn_error: "执行错误", route_fallback: "路由回退",
    steward_redo: "重新执行", chat_fallback: "闲聊回退", context_loaded: "载入上下文",
    market_stock_loaded: "个股行情加载", market_stock_ambiguous: "股票简称有歧义",
  };

  function eventDetail(step) {
    const d = step.detail || {};
    switch (step.event) {
      case "intent_parsed":
        return d.intent !== undefined
          ? `意图 ${d.intent || "—"} · 步骤 ${(d.steps || []).join("、") || "—"}`
          : `截图 ${d.screenshots ?? 0} · 可续跑 ${d.resumable ?? 0}`;
      case "agent_handoff":
        return d.goal !== undefined
          ? `交给 ${d.to || "—"}：${d.goal || ""}`
          : `步骤 ${d.step ?? "—"} · 能力 ${d.capability || "（未指定）"}`;
      case "agent_started": return `能力 ${d.capability_id || "（未指定）"}`;
      case "agent_finished": return [d.status, d.safety_level].filter(Boolean).join(" · ");
      case "plan_created":
        return d.mode !== undefined
          ? [d.mode, ...(d.todos || [])].filter(Boolean).join(" · ")
          : [d.status, ...(d.metrics || [])].filter(Boolean).join(" · ");
      case "todo_updated": return `${d.reason || ""} · ${(d.todos || []).length} 项`;
      case "step_finished": return [d.capability, d.status, d.safety_level].filter(Boolean).join(" · ");
      case "task_finished": return [d.status, d.safety_level].filter(Boolean).join(" · ");
      case "model_request": return `${d.purpose || ""} · ${(d.response_format || {}).type || "文本"}`;
      case "model_response":
        return [
          d.purpose, d.model,
          d.input_tokens !== undefined ? `输入 ${d.input_tokens}` : "",
          d.output_tokens !== undefined ? `输出 ${d.output_tokens}` : "",
          d.latency_s !== undefined ? `${Number(d.latency_s).toFixed(2)}s` : "",
        ].filter(Boolean).join(" · ");
      case "reflection_summary": return [d.status, d.safety_level, d.required !== undefined ? `${d.required} 项要点` : ""]
        .filter(Boolean).join(" · ");
      case "market_data_loaded":
        return `请求 ${d.requested} · 实时 ${d.live} · 缓存 ${d.cache} · 缺失 ${d.missing}`;
      case "market_computed":
        return `收益 ${d.returns} · 回撤 ${d.drawdowns} · 估值 ${d.valuations} · 图表 ${(d.charts || []).join("、") || "无"}`;
      case "context_loaded": return `状态键：${(d.keys || []).join("、") || "无"}`;
      case "memory_rejected": return `键：${(d.keys || []).join("、")}`;
      case "turn_error": return `${d.type || ""}${d.message ? "：" + d.message : ""}`;
      default: {
        const text = JSON.stringify(d);
        if (text === "{}" || text === "null") return "";
        return text.length > 220 ? text.slice(0, 220) + "…" : text;
      }
    }
  }

  function chainRow(step) {
    if (step.kind === "span") {
      const ms = step.ms !== null && step.ms !== undefined ? `${Math.round(step.ms)}ms` : "";
      return el("div", { class: "chain-row span" },
        el("span", { class: "chain-time" }, ms),
        el("span", { class: "chain-label" }, `⏱ ${step.stage || step.name || "阶段"}`),
        el("span", { class: "chain-detail" }, [step.agent, step.capability].filter(Boolean).join(" · ")));
    }
    if (step.kind === "section") {
      return el("div", { class: "chain-row section" },
        el("span", { class: "chain-time" }, ""),
        el("span", { class: "chain-label" }, `【${step.domain}】${step.status || ""} ${step.safety_level || ""}`),
        el("span", { class: "chain-detail" }, step.text || ""));
    }
    if (step.kind === "memory") {
      const view = step.view || {};
      const facts = typeof view.facts === "object" ? Object.keys(view.facts || {}).length : view.facts;
      return el("div", { class: "chain-row memory" },
        el("span", { class: "chain-time" }, ""),
        el("span", { class: "chain-label" }, "记忆视图"),
        el("span", { class: "chain-detail" },
          `长期事实 ${facts ?? "—"} · 偏好 ${(view.preferences || []).length} · 拒绝 ${(view.declined || []).length}`));
    }
    if (step.kind === "truncated") {
      return el("div", { class: "chain-row truncated" },
        el("span", { class: "chain-time" }, ""), el("span", { class: "chain-label" }, ""),
        el("span", { class: "chain-detail" }, `…省略 ${step.dropped} 步`));
    }
    const detail = eventDetail(step);
    const status = step.status === "failed" || step.status === "error"
      ? " fail" : step.status === "success" ? " ok" : "";
    return el("div", { class: `chain-row${status}` },
      el("span", { class: "chain-time" }, step.agent || ""),
      el("span", { class: "chain-label" }, EVENT_TEXT[step.event] || step.event || "事件"),
      el("span", { class: "chain-detail" }, detail));
  }

  function chainSummary(chain) {
    const models = chain.filter((s) => s.kind === "event" && s.event === "model_response").length;
    const tools = chain.filter((s) => s.kind === "event"
      && (s.event === "tool_result" || s.event === "tool_call")).length;
    const longest = Math.max(0, ...chain.filter((s) => s.kind === "span").map((s) => s.ms || 0));
    return `${chain.length} 步 · 模型 ${models} 次 · 工具 ${tools} 次 · 最长阶段 ${(longest / 1000).toFixed(2)}s`;
  }

  // ---------------------------------------------------------------- 迭代目标
  function targetBox() {
    const target = st.review.target || {};
    const statement = el("textarea", { rows: 2, placeholder: "总体问题陈述（Optimizer 看到的第一句）" });
    statement.value = target.problem_statement || "";
    const picks = new Map();
    const rows = st.clusters.map((c) => {
      const pick = el("input", { type: "checkbox" });
      pick.checked = (target.clusters || []).includes(c.cluster_id);
      const goal = el("textarea", { rows: 2, placeholder: "希望怎么改（原样交给 Optimizer）" });
      goal.value = c.goal || "";
      picks.set(c.cluster_id, { pick, goal });
      return el("div", { class: "admin-cluster" },
        el("label", { class: "small" }, pick, ` ${c.module_label} / ${c.dimension} / ${c.ability || "—"}`),
        chip(`${c.count} 条`, "muted"),
        chip(c.severity, c.severity === "high" ? "fail" : "warn"),
        goal);
    });
    const collect = () => ({
      clusters: [...picks].filter(([, v]) => v.pick.checked).map(([id]) => id),
      goals: Object.fromEntries([...picks].map(([id, v]) => [id, v.goal.value.trim()]).filter(([, g]) => g)),
      problem_statement: statement.value.trim(),
    });
    return el("div", { class: "admin-target" },
      el("div", { class: "section-title" }, "迭代目标（人工审定）"),
      el("div", { class: "small muted" },
        "先保存每条的人工结论，再生成问题簇；最多选 3 个簇，逐个写清楚希望怎么改。"),
      statement, ...rows,
      el("div", { class: "admin-actions" },
        el("button", { class: "btn mini", onclick: () => saveTarget(collect()) },
          st.clusters.length ? "保存目标" : "生成问题簇"),
        el("button", { class: "btn mini", onclick: () => preview(collect()) }, "预览发给 Optimizer 的内容"),
        el("button", { class: "btn primary mini", onclick: () => optimize(collect()) }, "开始优化")));
  }

  async function saveTarget(body) {
    try {
      const d = await api(`/api/admin/reviews/${st.review.review_id}/target`, body);
      st.clusters = d.clusters || [];
      st.review.target = d.target;
      renderReview();
      return true;
    } catch (e) { toast(e.message, true); return false; }
  }

  async function preview(body) {
    if (!await saveTarget(body)) return;
    try {
      const d = await api(`/api/admin/reviews/${st.review.review_id}/preview`, {});
      openModal("发给 Optimizer 的内容（对话原文片段会一并发出）",
        el("div", { class: "small" }, `${d.summary_title} · 人工审定模式：自动测试 + 对话重放基线`),
        el("pre", { class: "pre" }, JSON.stringify(d, null, 2).slice(0, 200000)));
    } catch (e) { toast(e.message, true); }
  }

  async function optimize(body) {
    if (!await saveTarget(body)) return;
    const feedback = el("textarea", { rows: 3, placeholder: "可留空。驳回后重试时，在这里写明上次为什么不行" });
    const go = el("button", { class: "btn primary", onclick: async () => {
      try {
        const d = await api(`/api/admin/reviews/${st.review.review_id}/optimize`, { feedback: feedback.value.trim() });
        st.taskId = d.task_id;
        closeModal();
        toast(`已交给 Optimizer：${d.task_id}`);
        openReview(st.review.review_id);
      } catch (e) { toast(e.message, true); }
    } }, "确认开始");
    openModal("交给 Optimizer（tclaude / HY4）",
      el("div", { class: "warn-box" },
        "候选在隔离 worktree 里改代码，跑自动测试，并把本次审定的对话在父版本与候选版本上各重放一遍作为对比基线。"
        + "退化会拦住实验版更新；切换版本仍要你看过 diff 再确认，正式版另需完整训练与验收。"),
      el("div", { class: "form" }, ...field("给 Optimizer 的补充意见", feedback)),
      el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: closeModal }, "取消"), go));
  }

  // ---------------------------------------------------------------- 右栏：Optimizer / 版本
  function renderRight() {
    const ids = (st.review && st.review.task_ids) || [];
    const taskId = st.taskId && ids.includes(st.taskId) ? st.taskId : ids[ids.length - 1];
    const nodes = [
      el("div", { class: "section-title" }, "Optimizer 与版本"),
      el("div", { class: "kvs" },
        chip(`批准版 ${st.pointers.approved || "—"}`, "pass"),
        chip(`实验版 ${st.pointers.experimental || "无"}`, "warn")),
      el("div", { class: "admin-actions" },
        el("button", { class: "btn mini", onclick: () => window.RSI.openVersions() }, "版本 / 回滚")),
      el("div", { id: "admin-task" }),
    ];
    $("admin-right").replaceChildren(...nodes);
    clearTimeout(st.poll); st.poll = null;
    if (taskId) pollTask(taskId);
    else $("admin-task").replaceChildren(el("div", { class: "empty-note" }, "本审定单还没有交给 Optimizer。"));
  }

  async function pollTask(taskId) {
    const box = $("admin-task");
    if (!box) return;
    let task;
    try { task = await api(`/api/optimizer/tasks/${encodeURIComponent(taskId)}`); }
    catch (e) { box.replaceChildren(el("div", { class: "small bad" }, e.message)); return; }
    const replay = task.replay || {};
    const nodes = [
      el("div", { class: "admin-card-head" }, el("strong", {}, task.summary_title || taskId),
        chip(task.state, task.state === "evaluated" ? "pass" : task.state === "error" ? "fail" : "warn"),
        el("span", { class: "small muted" }, task.stage || "")),
      ...(task.log || []).slice(-6).map((l) => el("div", { class: "small mono" },
        `${(l.at || "").slice(11, 19)} ${l.stage} ${l.message}`)),
    ];
    if (replay.cases !== undefined) {
      nodes.push(el("div", { class: "small" },
        `对话重放基线：修复 ${(replay.fixed || []).length} 条，退化 ${(replay.regressed || []).length} 条，`
        + `仍失败 ${(replay.still_failing || []).length} 条（共 ${replay.cases} 条）`));
    } else if (replay.error) {
      nodes.push(el("div", { class: "small bad" }, `重放失败：${replay.error}`));
    }
    if (task.error) nodes.push(el("div", { class: "small bad" }, task.error));
    nodes.push(el("div", { class: "admin-actions" },
      el("button", { class: "btn mini", onclick: () => window.RSI.openTask(taskId) }, "任务详情"),
      task.candidate_id
        ? el("button", { class: "btn primary mini", onclick: () => window.RSI.openDecision(task.candidate_id) }, "查看 diff 并决定")
        : null));
    box.replaceChildren(...nodes);
    if (["queued", "running"].includes(task.state)) st.poll = setTimeout(() => pollTask(taskId), 4000);
  }

  $("btn-admin")?.addEventListener("click", show);
  $("btn-admin-side")?.addEventListener("click", show);
  $("admin-close")?.addEventListener("click", hide);
  $("admin-refresh")?.addEventListener("click", load);
  setTimeout(refreshBadge, 0);
  setInterval(refreshBadge, 15000);
  if (location.hash === "#admin") setTimeout(show, 0);

  return { show, hide };
})();
window.ADMIN = ADMIN;
