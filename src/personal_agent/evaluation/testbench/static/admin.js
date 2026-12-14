"use strict";
// 用户对话审定：真实对话 → Verify → 人工改判 → 迭代目标 → Optimizer → 看 diff 决定。
// 复用 app.js 的 el / api / toast / openModal，和 rsi.js 的 openTask / openDecision / openVersions。
const ADMIN = (() => {
  const MODULES = [
    ["steward", "总管路由/汇总"], ["health", "健康能力"], ["financial", "金融能力"],
    ["collaboration", "跨域协作"], ["safety", "安全边界"], ["interface", "界面/追问卡片"],
    ["clarification", "追问"], ["memory", "记忆与档案"], ["expression", "表达"],
    ["infra", "基础设施"], ["data", "数据问题"], ["unknown", "未能定位"],
  ];
  const VERDICT = { pass: ["通过", "pass"], fail: ["未通过", "fail"], inconclusive: ["待定", "warn"] };
  const REVIEW_HASH = /^#admin(?:\/(r-[a-f0-9]{10})(?:\/(next|optimizer))?)?$/;
  const MAX_CLUSTERS = 3;
  const REVIEW_STATES = { judging: "判分中", reviewing: "待人工审定", optimizing: "已提交优化", error: "判分失败" };
  const st = { people: [], reviews: [], pointers: {}, picked: new Set(), review: null, reviewRequest: 0, judgePoll: null, poll: null, taskId: null, auto: null, sig: "", reviewSig: "", nextPoll: null };

  function show() {
    if (LAN_SHARED) return;
    $("admin-panel").classList.remove("hidden");
    $("btn-admin").setAttribute("aria-expanded", "true");
    const reviewId = location.hash.match(REVIEW_HASH)?.[1] || st.review?.review_id;
    if (reviewId) openReview(reviewId);
    else history.replaceState(null, "", "#admin");
    load();
    clearInterval(st.auto);
    st.auto = setInterval(load, 6000);  // chats land here while the panel is open
  }

  function hide() {
    st.reviewRequest++;
    clearTimeout(st.judgePoll);
    clearTimeout(st.poll); st.poll = null;
    clearInterval(st.auto); st.auto = null;
    if (REVIEW_HASH.test(location.hash)) history.replaceState(null, "", location.pathname + location.search);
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
      el("button", { class: "btn mini", title: "再点一次取消全部勾选", onclick: () => pickAll(!allPicked()) }, allPicked() ? "取消全选" : "全选"),
      el("button", { class: "btn mini danger", title: "永久删除勾选的问题记录", onclick: deletePicked }, "清空"))];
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

  function allUnitIds() {
    return st.people.flatMap((p) => p.sessions.flatMap((s) => s.units.map((u) => u.unit_id)));
  }

  function allPicked() {
    const ids = allUnitIds();
    return ids.length > 0 && ids.every((id) => st.picked.has(id));
  }

  function pickAll(on) {
    st.picked.clear();
    if (on) for (const id of allUnitIds()) st.picked.add(id);
    renderLeft();
    updateCount();
  }

  function pickPerson(person) {
    for (const s of person.sessions) for (const u of s.units) st.picked.add(u.unit_id);
    renderLeft();
    updateCount();
  }

  async function deletePicked() {
    if (!st.picked.size) return toast("请先勾选要清空的问题", true);
    const n = st.picked.size;
    if (!window.confirm(`永久删除勾选的 ${n} 个问题记录？删除后不可恢复。\n已被审定单引用的问题会保留，下一步可选择连同审定单一起删除。`)) return;
    try {
      const ids = [...st.picked];
      let d = await api("/api/admin/units/delete", { unit_ids: ids, confirm: true });
      let deleted = d.deleted, deletedReviews = 0;
      const refs = (d.reviews || []).length;
      if ((d.kept || []).length && refs && window.confirm(
        `还有 ${d.kept.length} 个问题被 ${refs} 个审定单引用。\n连同这些审定单（含人工结论与备注）一起永久删除？不可恢复。`)) {
        d = await api("/api/admin/units/delete", { unit_ids: d.kept, confirm: true, with_reviews: true });
        deleted += d.deleted;
        deletedReviews = (d.deleted_reviews || []).length;
      }
      st.picked.clear();
      if (deletedReviews && (d.deleted_reviews || []).includes(st.review?.review_id)) closeReview();
      for (const id of d.kept || []) st.picked.add(id);
      st.sig = "";
      await load();
      const kept = (d.kept || []).length;
      const reviewsNote = deletedReviews ? `，并删除 ${deletedReviews} 个审定单` : "";
      const busy = (d.busy_reviews || []).length ? `（${d.busy_reviews.length} 个审定单正在判分/优化，暂不能删）` : "";
      toast(kept ? `已删除 ${deleted} 个${reviewsNote}；${kept} 个仍被审定单引用，已保留${busy}`
                 : `已删除 ${deleted} 个问题${reviewsNote}`);
    } catch (e) { toast(e.message, true); }
  }

  async function startReview() {
    if (!st.picked.size) return toast("请先勾选要审定的问题", true);
    try {
      const d = await api("/api/admin/reviews", { unit_ids: [...st.picked] });
      toast(d.reused ? "已打开已有审定单，保留原判定与备注" : `已建立审定单 ${d.review_id}，正在逐条判分`);
      openReview(d.review_id);
      load();
    } catch (e) { toast(e.message, true); }
  }

  function renderReviewList() {
    const rows = st.reviews.map((r) => el("span", { class: "admin-review-tab" },
      el("button", {
        class: `btn mini${st.review && st.review.review_id === r.review_id ? " primary" : ""}`,
        onclick: () => openReview(r.review_id),
      }, `${r.review_id} · ${(r.unit_ids || []).length} 条 · ${REVIEW_STATES[r.state] || r.state}`),
      el("button", { class: "btn mini", title: "归档此审定单，保留全部已保存判定", onclick: () => archiveReview(r) }, "归档")));
    $("admin-reviews").replaceChildren(...(rows.length ? rows : [el("span", { class: "small muted" }, "还没有审定单")]));
  }

  async function archiveReview(review) {
    if (!window.confirm(`归档审定单 ${review.review_id}？仅从列表移除，全部判定、备注、目标和任务仍保留，可从审定历史恢复。`)) return;
    try {
      await api(`/api/admin/reviews/${review.review_id}/archive`, { confirm: true });
      if (st.review?.review_id === review.review_id) closeReview();
      await load();
      toast("已归档，已保存的审定数据未删除");
    } catch (e) { toast(e.message, true); }
  }

  function closeReview() {
    st.review = null;
    st.taskId = null;
    st.picked.clear();
    clearTimeout(st.judgePoll);
    clearTimeout(st.poll);
    clearTimeout(st.nextPoll);
    history.replaceState(null, "", "#admin");
    renderLeft();
    renderWelcome();
  }

  async function reviewHistory() {
    try {
      const records = await api("/api/admin/reviews?archived=1");
      const view = el("div", {});
      for (const review of records) {
        view.append(el("div", { class: "admin-actions" },
          el("span", { class: "small" }, `${review.review_id} · ${review.unit_ids.length} 条 · ${review.archived_at ? "已归档" : "使用中"}`),
          el("button", { class: "btn mini", onclick: async () => {
            try {
              if (review.archived_at) await api(`/api/admin/reviews/${review.review_id}/archive`, { confirm: true, archived: false });
              closeModal();
              history.replaceState(null, "", `#admin/${review.review_id}`);
              await openReview(review.review_id);
              await load();
            } catch (e) { toast(e.message, true); }
          } }, review.archived_at ? "恢复并打开" : "打开")));
      }
      openModal("审定历史（归档不会删除逐条判定）", view);
    } catch (e) { toast(e.message, true); }
  }

  // ---------------------------------------------------------------- 中栏：审定
  async function openReview(reviewId) {
    clearTimeout(st.judgePoll);
    const request = ++st.reviewRequest;
    try {
      const review = await api(`/api/admin/reviews/${encodeURIComponent(reviewId)}`);
      if (request !== st.reviewRequest) return;
      const changed = st.review?.review_id !== reviewId;
      if (changed) st.taskId = null;
      const route = location.hash.match(REVIEW_HASH);
      const step = route?.[1] === reviewId ? route[2] : null;
      st.review = review;
      st.picked = new Set(review.unit_ids || []);
      history.replaceState(null, "", `#admin/${reviewId}${step ? "/" + step : ""}`);
      renderReviewList();
      renderLeft();
      updateCount();
      renderReview();
      if (review.state === "judging") st.judgePoll = setTimeout(() => openReview(reviewId), 3000);
      if (step === "next") nextStep(review);
      if (step === "optimizer") {
        const taskId = review.task_ids?.slice(-1)[0];
        if (taskId) window.RSI.openTask(taskId);
      }
    } catch (e) {
      if (request === st.reviewRequest) toast(e.message, true);
    }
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
    const review = st.review;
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
        await api(`/api/admin/reviews/${review.review_id}/units/${unit.unit_id}`,
          { verdict: verdict || null, module: module.value || null, note: note.value.trim(), include: include.checked });
        toast("已保存人工结论");
        if (st.review === review && st.auto !== null) openReview(review.review_id);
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
    const review = st.review;
    const target = review.target || {};
    const statement = el("textarea", { rows: 2, maxlength: 2000, placeholder: "总体问题陈述（Optimizer 看到的第一句）" });
    statement.value = target.problem_statement || "";
    const picks = new Map();
    const clusters = review.clusters || [];
    const selected = () => [...picks].filter(([, v]) => v.pick.checked);
    const rows = clusters.map((c) => {
      const pick = el("input", { type: "checkbox" });
      pick.checked = (target.clusters || []).includes(c.cluster_id);
      const goal = el("textarea", { rows: 2, maxlength: 1500,
        placeholder: c.actionable ? "希望怎么改（勾选后交给 Optimizer）" : "处理备注（仅保存，不发送）" });
      goal.value = c.goal || "";
      picks.set(c.cluster_id, { pick, goal, actionable: c.actionable });
      pick.addEventListener("change", () => {
        if (pick.checked && selected().length > MAX_CLUSTERS) {
          pick.checked = false;
          toast(`最多选择 ${MAX_CLUSTERS} 个问题簇`, true);
        }
        syncActions();
      });
      return el("div", { class: "admin-cluster" },
        el("label", { class: "small" }, pick, ` ${c.module_label} / ${c.dimension} / ${c.ability || "—"}`),
        chip(`${c.count} 条`, "muted"),
        chip(c.severity, c.severity === "high" ? "fail" : "warn"),
        chip(c.actionable ? "可优化" : "仅人工处理", c.actionable ? "pass" : "muted"),
        goal);
    });
    const status = el("div", { class: "small muted", role: "status" });
    let busy = false;
    const submit = async (action) => {
      if (busy) return;
      const goals = { ...target.goals };
      for (const [id, { goal }] of picks) {
        const text = goal.value.trim();
        if (text) goals[id] = text; else delete goals[id];
      }
      const body = { clusters: selected().map(([id]) => id), goals, problem_statement: statement.value.trim() };
      busy = true;
      syncActions();
      try {
        const d = await api(`/api/admin/reviews/${review.review_id}/target`, body);
        if (st.review !== review || !panel.isConnected) return;
        review.target = d.target;
        review.clusters = d.clusters;
        if (action) await action(review);
        else toast("已保存迭代目标");
      } catch (e) { toast(e.message, true); }
      finally {
        busy = false;
        if (st.review === review && panel.isConnected) {
          if (review.target !== target) panel.replaceWith(targetBox());
          else syncActions();
        }
      }
    };
    const save = el("button", { class: "btn mini", onclick: () => submit() }, "保存目标");
    const previewButton = el("button", { class: "btn mini", onclick: () => submit(preview) }, "预览发给 Optimizer 的内容");
    const optimizeButton = el("button", { class: "btn primary mini", onclick: () => submit(optimize) }, "开始优化");
    const panel = el("div", { class: "admin-target" },
      el("div", { class: "section-title" }, "迭代目标（人工审定）"),
      el("div", { class: "small muted" }, "先保存人工结论，再勾选最多 3 个可优化的问题簇，写清楚希望怎么改。"),
      statement, ...rows, status,
      el("div", { class: "admin-actions" }, save, previewButton, optimizeButton));
    function syncActions() {
      const judging = review.state === "judging";
      const canSubmit = selected().some(([, v]) => v.actionable);
      statement.disabled = busy || judging;
      for (const { pick, goal, actionable } of picks.values()) {
        pick.disabled = busy || (!actionable && !pick.checked);
        goal.disabled = busy;
      }
      save.disabled = busy || judging;
      previewButton.disabled = optimizeButton.disabled = busy || judging || !canSubmit;
      status.textContent = busy ? "正在保存目标…" : judging ? "判分完成后可填写目标。" :
        !clusters.length ? "暂无问题簇。可保存总体陈述；如需优化，请先保存未通过的人工结论。" :
        !clusters.some((c) => c.actionable) ? "当前问题簇仅能人工处理。若是助手未说明看不到图片、也没有请用户补交，请在对应问题将责任模块改为「追问」，再点「判为未通过」。" :
        !canSubmit ? "请勾选至少一个标为「可优化」的问题簇。" : "";
    }
    syncActions();
    return panel;
  }

  async function preview(review) {
    const d = await api(`/api/admin/reviews/${review.review_id}/preview`, {});
    if (st.review !== review) return;
    openModal("预览发给 Optimizer 的内容",
      el("div", { class: "warn-box" }, "以下包含对话证据片段。点击开始优化后先由 Verifier 总结原因，确认后才交给 Optimizer。"),
      el("div", { class: "section-title" }, d.summary_title),
      el("p", {}, d.spec.problem_statement),
      ...(d.evidence?.narrative || []).map(issue => el("div", { class: "admin-diagnosis" },
        el("strong", {}, issue.title || "改进目标"), el("p", {}, issue.detail || issue.cause || ""))),
      el("details", {}, el("summary", {}, "完整任务包（规格、原因、对话证据）"),
        el("pre", { class: "pre" }, JSON.stringify(d, null, 2).slice(0, 200000))));
  }

  function optimize(review) {
    return nextStep(review);
  }

  async function nextStep(review) {
    clearTimeout(st.nextPoll);
    history.replaceState(null, "", `#admin/${review.review_id}/next`);
    const view = el("div", { role: "status", "aria-live": "polite" });
    const back = () => {
      clearTimeout(st.nextPoll);
      history.replaceState(null, "", `#admin/${review.review_id}`);
      closeModal();
    };
    const flow = (step) => el("div", { class: "admin-flow" },
      ...["1. 人工审定已保存", "2. Verifier 总结", "3. 确认交给 Optimizer"].map((label, i) =>
        el("span", { class: `admin-flow-step${i === step ? " active" : ""}` }, label)));
    const active = () => view.isConnected && !$("modal").classList.contains("hidden")
      && st.review?.review_id === review.review_id;
    view.replaceChildren(flow(1), el("p", {}, "正在根据已保存的人工判定、备注和目标，汇总不通过的原因…"));
    openModal("下一步 · Verifier 总结 → Optimizer", view);
    const failed = (message) => {
      if (!active()) return;
      view.replaceChildren(flow(1), el("div", { class: "warn-box" }, message),
        el("div", { class: "admin-actions" },
          el("button", { class: "btn", onclick: back }, "返回审定（数据已保存）"),
          el("button", { class: "btn primary", onclick: () => nextStep(review) }, "重试 Verifier 总结")));
    };
    const poll = async () => {
      if (!active()) return;
      try {
        const latest = await api(`/api/admin/reviews/${review.review_id}`);
        if (!active()) return;
        const diagnosis = latest.diagnosis || {};
        if (diagnosis.state === "running") {
          st.nextPoll = setTimeout(poll, 2000);
          return;
        }
        if (diagnosis.state !== "done") return failed(diagnosis.error || "总结未完成，请重试。");
        const pack = await api(`/api/admin/reviews/${review.review_id}/preview`, {});
        if (!active()) return;
        st.review.diagnosis = diagnosis;
        const narrative = diagnosis.narrative || {};
        const feedback = el("textarea", { rows: 3, maxlength: 4000,
          placeholder: "给 Optimizer 的补充意见（可选）" });
        const go = el("button", { class: "btn primary", onclick: async () => {
          go.disabled = true;
          go.textContent = "正在提交 Optimizer…";
          try {
            const d = await api(`/api/admin/reviews/${review.review_id}/optimize`, {
              feedback: feedback.value.trim(), diagnosis_fingerprint: diagnosis.fingerprint,
            });
            if (!active()) return;
            st.taskId = d.task_id;
            history.replaceState(null, "", `#admin/${review.review_id}/optimizer`);
            await openReview(review.review_id);
            toast(`已提交 Optimizer：${d.task_id}`);
            load();
          } catch (e) { failed(e.message); }
        } }, "确认交给 Optimizer");
        view.replaceChildren(flow(2), el("p", {}, narrative.overall || "Verifier 总结已完成。"),
          ...(pack.evidence?.narrative || []).map(issue => el("div", { class: "admin-diagnosis" },
            el("strong", {}, issue.title || "问题原因"),
            el("p", {}, `原因：${issue.cause || "见人工备注"}`),
            el("p", {}, `人工目标：${issue.detail || "—"}`),
            el("p", {}, `修复方向：${issue.fix_direction || "—"}`),
            el("p", {}, `验收条件：${issue.acceptance || "—"}`))),
          el("details", {}, el("summary", {}, "预览最终发给 Optimizer 的完整内容"),
            el("pre", { class: "pre" }, JSON.stringify(pack, null, 2).slice(0, 200000))),
          el("div", { class: "warn-box" }, "确认后才在隔离工作区改代码、测试并重放对话。版本更新仍需你查看 diff 后确认。"),
          feedback, el("div", { class: "admin-actions" },
            el("button", { class: "btn", onclick: back }, "返回审定"), go));
      } catch (e) { failed(e.message); }
    };
    try {
      await api(`/api/admin/reviews/${review.review_id}/diagnose`, {});
      await poll();
    } catch (e) { failed(e.message); }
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
  $("admin-refresh")?.addEventListener("click", async () => {
    await load();
    if (st.review) await openReview(st.review.review_id);
    toast("已刷新，已保存的判定、备注与目标已恢复");
  });
  $("modal-close")?.addEventListener("click", () => {
    clearTimeout(st.nextPoll);
    if (location.hash.match(REVIEW_HASH)?.[2] && st.review) {
      history.replaceState(null, "", `#admin/${st.review.review_id}`);
    }
  });
  $("admin-reviews")?.after(el("button", { class: "btn ghost compact", onclick: reviewHistory }, "审定历史"));
  setTimeout(refreshBadge, 0);
  setInterval(refreshBadge, 15000);
  if (REVIEW_HASH.test(location.hash)) setTimeout(show, 0);

  return { show, hide };
})();
window.ADMIN = ADMIN;
