"use strict";
// RSI loop UI: Verifier summaries, supplements, Optimizer, versions/rollback, memory & profile,
// user conversations. Uses the helpers from app.js (el, $, api, toast, chip, openModal, …).
// All dynamic content goes through textContent / DOM APIs — never innerHTML.

const RSI = (() => {
  const SVG = "http://www.w3.org/2000/svg";
  const rsi = { conv: null, notified: new Set(), pollStatus: null };

  // ---------------------------------------------------------------- mermaid-lite renderer
  // Supports: `flowchart LR`, nodes A["label"] / A{"label"}, edges -->, -.->, -->|label|,
  // `:::changed` class. Layout: longest-path layering left→right.
  function parseFlow(src) {
    const nodes = new Map();
    const edges = [];
    const node = (id, label, shape, changed) => {
      const cur = nodes.get(id) || { id, label: id, shape: "box", changed: false };
      if (label) cur.label = label.replace(/\\n/g, "\n");
      if (shape) cur.shape = shape;
      if (changed) cur.changed = true;
      nodes.set(id, cur);
      return id;
    };
    const nodeRe = /^(\w+)(?:\["([^"]*)"\]|\{"([^"]*)"\})?(:::changed)?$/;
    const parseNode = (text) => {
      const m = nodeRe.exec(text.trim());
      if (!m) return null;
      return node(m[1], m[2] ?? m[3], m[3] !== undefined ? "diamond" : null, Boolean(m[4]));
    };
    for (const raw of src.split("\n").slice(1)) {
      const line = raw.trim();
      if (!line || line.startsWith("classDef")) continue;
      const em = /^(.+?)\s*(-->|-\.->)\s*(?:\|([^|]*)\|\s*)?(.+)$/.exec(line);
      if (em) {
        const a = parseNode(em[1]);
        const b = parseNode(em[4]);
        if (a && b) edges.push({ a, b, dashed: em[2] === "-.->", label: em[3] || "" });
      } else {
        parseNode(line);
      }
    }
    return { nodes: [...nodes.values()], edges };
  }

  function renderFlow(src) {
    if (!src) return el("div", { class: "muted" }, "—");
    const { nodes, edges } = parseFlow(src);
    // Ignore dashed edges and DFS back-edges (cycles such as the supplement loop) for layering.
    const out = new Map(nodes.map((n) => [n.id, []]));
    for (const e of edges) if (!e.dashed) out.get(e.a).push(e);
    const color = new Map();
    const back = new Set();
    const visit = (id) => {
      color.set(id, 1);
      for (const e of out.get(id)) {
        const c = color.get(e.b) || 0;
        if (c === 1) back.add(e);
        else if (c === 0) visit(e.b);
      }
      color.set(id, 2);
    };
    for (const n of nodes) if (!color.get(n.id)) visit(n.id);
    const layer = new Map(nodes.map((n) => [n.id, 0]));
    for (let i = 0; i < nodes.length; i += 1) {
      let changed = false;
      for (const e of edges) {
        if (e.dashed || back.has(e)) continue;
        if (layer.get(e.b) < layer.get(e.a) + 1) { layer.set(e.b, layer.get(e.a) + 1); changed = true; }
      }
      if (!changed) break;
    }
    for (const e of edges) {  // dashed-only nodes sit just left of their target
      if (e.dashed && !edges.some((x) => !x.dashed && (x.a === e.a || x.b === e.a))) {
        layer.set(e.a, Math.max(0, layer.get(e.b) - 1));
      }
    }
    const columns = new Map();
    for (const n of nodes) {
      const l = layer.get(n.id);
      if (!columns.has(l)) columns.set(l, []);
      columns.get(l).push(n);
    }
    const W = 170, H = 54, GX = 60, GY = 26;
    const pos = new Map();
    let maxRows = 0;
    for (const [l, col] of columns) {
      maxRows = Math.max(maxRows, col.length);
      col.forEach((n, r) => pos.set(n.id, { x: 10 + l * (W + GX), y: 10 + r * (H + GY) }));
    }
    const width = 20 + columns.size * (W + GX);
    const height = 20 + maxRows * (H + GY);
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.setAttribute("class", "flow-svg");
    svg.setAttribute("role", "img");
    const defs = document.createElementNS(SVG, "defs");
    const marker = document.createElementNS(SVG, "marker");
    for (const [k, v] of Object.entries({ id: "arrow", viewBox: "0 0 10 10", refX: "10", refY: "5", markerWidth: "7", markerHeight: "7", orient: "auto" })) marker.setAttribute(k, v);
    const tip = document.createElementNS(SVG, "path");
    tip.setAttribute("d", "M0,0 L10,5 L0,10 z");
    tip.setAttribute("class", "flow-arrow");
    marker.append(tip);
    defs.append(marker);
    svg.append(defs);
    const add = (tag, attrs, text) => {
      const n = document.createElementNS(SVG, tag);
      for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
      if (text !== undefined) n.textContent = text;
      svg.append(n);
      return n;
    };
    for (const e of edges) {
      const a = pos.get(e.a), b = pos.get(e.b);
      if (!a || !b) continue;
      const forward = b.x > a.x;
      const x1 = forward ? a.x + W : a.x + W / 2, y1 = forward ? a.y + H / 2 : a.y + H;
      const x2 = forward ? b.x : b.x + W / 2, y2 = forward ? b.y + H / 2 : b.y + H;
      const mx = (x1 + x2) / 2;
      const d = forward ? `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`
        : `M${x1},${y1} C${x1},${y1 + 40} ${x2},${y2 + 40} ${x2},${y2}`;
      add("path", { d, class: `flow-edge${e.dashed ? " dashed" : ""}`, "marker-end": "url(#arrow)" });
      if (e.label) add("text", { x: mx, y: (y1 + y2) / 2 - 4, class: "flow-edge-label", "text-anchor": "middle" }, e.label);
    }
    for (const n of nodes) {
      const p = pos.get(n.id);
      const cls = `flow-node${n.changed ? " changed" : ""}`;
      if (n.shape === "diamond") {
        add("polygon", { points: `${p.x + W / 2},${p.y} ${p.x + W},${p.y + H / 2} ${p.x + W / 2},${p.y + H} ${p.x},${p.y + H / 2}`, class: cls });
      } else {
        add("rect", { x: p.x, y: p.y, width: W, height: H, rx: 8, class: cls });
      }
      const lines = n.label.split("\n").flatMap((s) => s.match(/.{1,13}/g) || [""]).slice(0, 3);
      lines.forEach((t, i) => add("text", {
        x: p.x + W / 2, y: p.y + H / 2 + (i - (lines.length - 1) / 2) * 15 + 4,
        class: "flow-text", "text-anchor": "middle",
      }, t));
    }
    return el("div", { class: "flow-wrap" }, svg);
  }

  function renderDiff(text) {
    if (!text) return el("div", { class: "muted" }, "（无 diff）");
    const lines = text.split("\n").slice(0, 6000);
    return el("pre", { class: "diff" }, ...lines.map((l) => el("span", {
      class: l.startsWith("+++") || l.startsWith("---") ? "d-file" : l.startsWith("@@") ? "d-hunk"
        : l.startsWith("+") ? "d-add" : l.startsWith("-") ? "d-del" : l.startsWith("diff ") ? "d-file" : "",
    }, `${l}\n`)));
  }

  const gateList = (gate) => el("div", { class: "checks" }, ...(gate?.checks || []).map((c) => el("div", {
    class: `check ${c.level === "info" ? "inconclusive" : c.passed ? "pass" : "fail"}`,
  }, el("div", { class: "icon" }, c.level === "info" ? "i" : c.passed ? "✓" : "✗"),
  el("div", {}, el("div", { class: "item" }, c.gate, " ", chip(c.level === "release" ? "正式发布" : c.level === "info" ? "提示" : "实验更新", "muted")),
    el("div", { class: "detail" }, c.detail || ""),
    c.cases?.length ? el("div", { class: "mono small" }, c.cases.join(", ")) : null))));

  // ---------------------------------------------------------------- Verifier summary
  async function openSummary(runId) {
    const body = el("div", {}, el("div", { class: "muted" }, "生成中…"));
    openModal(`Verifier 总结 · ${runId}`, body);
    try {
      let data = await api(`/api/runs/${encodeURIComponent(runId)}/verifier-summary`);
      // 缓存的旧版本总结缺字段，统计类信息直接按当前版本重算（不触发模型诊断）。
      if (!LAN_VIEWER && data.round?.summary_version !== "verifier-summary-v1.2") {
        data = await api(`/api/runs/${encodeURIComponent(runId)}/verifier-summary`, { narrative: false });
      }
      body.replaceChildren(renderSummary(runId, data));
    } catch (e) { body.replaceChildren(el("div", { class: "warn-box" }, e.message)); }
  }

  function renderSummary(runId, data, message = "", selectedBatch = "") {
    const r = data.round;
    const s = r.stats;
    const sevCls = (sev) => sev === "high" ? "fail" : sev === "medium" ? "warn" : "muted";
    // One problem cluster, reused by the round view and by each per-batch view.
    const clusterNode = (c) => el("details", { class: "cluster" },
      el("summary", {}, chip(c.severity, sevCls(c.severity)),
        ` ${c.module_label} / ${c.dimension} / ${c.ability || "-"} · ${c.count} 条 · ${c.families} 族`),
      el("div", { class: "small" }, "高频失败项：", ...(c.top_checks || []).map(([t, n]) => chip(`${t}×${n}`, "muted"))),
      ...(c.examples || []).map((ex) => el("div", { class: "example" },
        el("div", { class: "mono" }, `${ex.case_id} · 期望 ${ex.expected.status}/${ex.expected.safety_level || "-"} · 实际 ${ex.actual.status}/${ex.actual.safety_level || "-"} · ${ex.actual.sub_function || ""}`),
        el("div", { class: "small" }, ex.user_input),
        ...(ex.failed_checks || []).map((f) => el("div", { class: "small fail-text" }, `✗ [${f.dimension}] ${f.item} — ${f.detail || ""}`)))),
      el("div", { class: "mono small" }, (c.case_ids || []).join(", ")));
    const view = el("div", {});
    const isCurrent = () => view.isConnected && !$("modal").classList.contains("hidden");
    const status = el("div", { role: "status", "aria-live": "polite" });
    const showStatus = (text, kind) => {
      status.textContent = text;
      status.className = kind === "error" ? "warn-box" : kind === "success" ? "ok-box" : "muted small";
    };
    if (message) showStatus(message, "success");
    const eligible = r.clusters.filter(c => !["unknown", "infra", "data", "verifier"].includes(c.module) && c.count > (c.inconclusive || 0));
    const blocked = !r.optimizer_visible ? "独立验收结果不能交给 Optimizer" :
      r.low_sample ? "样本量不足，本批次仅用于诊断" :
      !r.complete || r.coverage?.uncovered.length ? "运行未完整、仍有待补充样本或失败未归因" :
      !eligible.length ? "本轮没有可交给 Optimizer 的问题簇" :
      !r.full_training ? "该轮是抽样或定向回归，只做单簇专项优化" : "";
    let busy = false;
    let taskId = "";
    const runAction = async (button, pending, action) => {
      if (busy) return;
      busy = true;
      const label = button.textContent;
      const controls = [...view.querySelectorAll("button:not(:disabled)")];
      for (const control of controls) control.disabled = true;
      button.textContent = pending;
      showStatus(pending);
      try { await action(); }
      catch (e) { showStatus(`操作失败：${e.message}`, "error"); }
      finally {
        busy = false;
        button.textContent = label;
        for (const control of controls) control.disabled = false;
        if (taskId) startOpt.textContent = "查看 Optimizer 任务";
      }
    };
    const regen = (narrative, batchId = "") => async () => {
      const fresh = await api(`/api/runs/${encodeURIComponent(runId)}/verifier-summary`,
        LAN_VIEWER ? undefined : { narrative, ...(batchId ? { batch_id: batchId } : {}) });
      if (!fresh.round) throw new Error("没有可用的 Verifier 总结");
      if (!isCurrent()) return;
      const diagnosis = batchId ? fresh.batches?.find(b => b.batch_id === batchId) : fresh.round;
      const done = narrative ? (diagnosis?.narrative ? `${batchId ? "本批" : "全轮"}中文诊断已生成` : "") :
        LAN_VIEWER ? "总结已刷新" : "统计已更新";
      const updated = renderSummary(runId, fresh, done, batchId);
      view.replaceWith(updated);
      if (batchId) updated.querySelector("[data-summary-selected]")?.scrollIntoView({ block: "nearest" });
    };
    const recount = el("button", { class: "btn", onclick: () => runAction(recount, "正在读取结果并统计…", regen(false)) },
      LAN_VIEWER ? "刷新总结" : "重新统计");
    const diagnose = el("button", {
      class: "btn", disabled: r.run_state === "running",
      onclick: () => runAction(diagnose, "正在等待模型生成诊断…", regen(true)),
    }, "HY4 生成全轮诊断");
    const startOpt = el("button", {
      class: "btn primary", disabled: Boolean(blocked), title: blocked,
      onclick: () => runAction(startOpt, taskId ? "正在读取任务…" : "正在提交 Optimizer 任务…", async () => {
        if (!taskId) {
          const task = await api("/api/optimizer/start", { run_id: runId });
          if (!task.task_id) throw new Error("未收到任务编号，请先到 Optimizer 列表确认是否已提交");
          taskId = task.task_id;
        }
        showStatus(`Optimizer 任务 ${taskId} 已提交：按全轮清单逐簇生成修改`, "success");
        if (isCurrent()) await openTask(taskId, isCurrent, (e) => {
          showStatus(`任务 ${taskId} 已提交；读取进度失败：${e.message}`, "error");
        });
      }),
    }, eligible.length ? `优化全部 ${eligible.length} 簇` : "交给 Optimizer 迭代");
    const nodes = [
      el("div", { class: "cards" },
        ...[["计分样本", s.counted], ["通过率", pct(s.pass_rate)], ["追问通过", s.pass_clarify], ["回答通过", s.pass_answer],
          ["失败", s.verdicts.fail || 0], ["裁判未判定", s.verdicts.inconclusive || 0], ["待补充", s.verdicts.pending_input || 0]]
          .map(([k, v]) => el("div", { class: "card" }, el("div", { class: "k" }, k), el("div", { class: "v" }, String(v ?? "—"))))),
      el("div", { class: r.complete ? "ok-box" : "warn-box" },
        r.run_state === "running" ? "运行中：以下是已落盘结果的临时统计" :
          r.complete ? "本轮没有待补充的样本" : `尚未满足优化条件 · 待补充 ${r.pending_input.length} 条${r.supplementing?.length ? `，补充执行中 ${r.supplementing.length} 条` : ""}`,
        r.optimizer_visible ? "" : " · 独立验收：结论不交给 Optimizer"),
      el("div", { class: "form-actions" }, recount, ...(LAN_SHARED ? [] : [diagnose, startOpt])),
      status,
      !LAN_SHARED && blocked ? el("div", { class: "muted small" }, blocked) : null,
    ];
    const diagnosisNodes = (summary) => {
      if (summary.narrative_error) return el("div", { class: "warn-box", role: "alert" }, `中文诊断未生成：${summary.narrative_error}`);
      const n = summary.narrative;
      if (!n) return null;
      return el("div", {}, el("div", { class: "section-title" }, summary.batch_id ? "本批诊断（HY4）" : "全轮诊断（HY4）"),
        el("p", {}, n.overall || ""),
        ...n.issues.map(issue => el("div", { class: "issue" },
          el("div", { class: "issue-title" }, issue.title, chip(issue.module || "", "brand")),
          el("div", {}, `原因假设：${issue.cause}`), el("div", {}, `修复方向：${issue.fix_direction}`),
          el("div", {}, `验收：${issue.acceptance}`), el("div", {}, `不得退化：${issue.keep}`),
          el("div", { class: "mono small" }, issue.case_ids.join(", ")))),
        n.uncertain.length ? el("div", { class: "warn-box" }, `待复核：${n.uncertain.join("；")}`) : null);
    };
    nodes.push(diagnosisNodes(r));
    const contrast = (items) => items?.length ? el("details", { class: "cluster" },
      el("summary", {}, `成功对照（${items.length} 条）`),
      ...items.map(c => el("div", { class: "example" }, el("div", { class: "mono" }, `${c.case_id} · ${c.ability}`),
        el("div", {}, c.user_input), el("div", { class: "small muted" }, c.reply)))) : null;
    if (s.planned != null) nodes.push(el("div", { class: "small muted" },
      `已记录 ${s.total}/${s.planned} · 未执行 ${s.missing || 0} · 跳过 ${s.verdicts.skipped || 0} · 异常 ${s.verdicts.error || 0}`));
    if (!LAN_SHARED && eligible.length) nodes.push(el("div", { class: "ok-box" },
      `可优化 ${eligible.length} 簇；优先 ${eligible[0].module_label} / ${eligible[0].dimension} / ${eligible[0].ability || "—"}，涉及 ${eligible[0].batch_ids?.length || 1} 批`));
    nodes.push(contrast(r.contrast));
    nodes.push(el("div", { class: "section-title" }, `全轮问题簇（${r.clusters.length}）· 按严重度与跨批复现排序`),
      el("div", { class: "kvs" }, ...Object.entries(r.by_module || {}).map(([k, v]) => el("span", { class: "chip muted" }, `${k} ${v}`))));
    for (const c of r.clusters) nodes.push(clusterNode(c));
    if (r.coverage.uncovered.length) nodes.push(el("div", { class: "warn-box" }, `未被问题簇覆盖的失败：${r.coverage.uncovered.join(", ")}`));

    // Per-batch Verifier summary: each batch (≤50 同族相邻样本) expandable with its own clusters.
    const batches = data.batches || [];
    nodes.push(el("div", { class: "section-title" }, `每批次 Verifier 总结（${batches.length} 批）`));
    if (!batches.length) nodes.push(el("div", { class: "muted small" }, "本轮没有可计分样本，暂无批次总结。"));
    for (const b of batches) {
      const bs = b.stats || {};
      const bv = bs.verdicts || {};
      const pend = (b.pending_input || []).length;
      const selected = selectedBatch === b.batch_id;
      const batchDiagnose = el("button", { class: "btn", disabled: r.run_state === "running",
        onclick: () => runAction(batchDiagnose, "正在生成本批诊断…", regen(true, b.batch_id)),
      }, "HY4 生成本批诊断");
      nodes.push(el("details", { class: "cluster", ...(selected ? { open: true, "data-summary-selected": "true" } :
        batches.length === 1 ? { open: true } : {}) },
        el("summary", {},
          chip(b.source === "acceptance" ? "验收" : b.source === "user" ? "用户" : "训练", "muted"),
          ` ${b.batch_id} · ${bs.total || 0} 条 · 通过 ${pct(bs.pass_rate)} · 失败 ${bv.fail || 0} · 问题簇 ${(b.clusters || []).length}${bv.inconclusive ? ` · 裁判未判定 ${bv.inconclusive}` : ""}${pend ? ` · 待补充 ${pend}` : ""}`),
        el("div", { class: "cards" },
          ...[["计分", bs.counted], ["通过率", pct(bs.pass_rate)], ["追问通过", bs.pass_clarify],
            ["回答通过", bs.pass_answer], ["失败", bv.fail || 0],
            ["裁判未判定", bv.inconclusive || 0], ["待补充", pend]]
            .map(([k, v]) => el("div", { class: "card" }, el("div", { class: "k" }, k), el("div", { class: "v" }, String(v ?? "—"))))),
        (b.clusters || []).length
          ? el("div", {}, el("div", { class: "small muted" }, "本批问题簇："), ...b.clusters.map(clusterNode))
          : el("div", { class: "ok-box small" }, "本批无失败簇。"),
        contrast(b.contrast),
        LAN_SHARED ? null : el("div", { class: "form-actions" }, batchDiagnose),
        diagnosisNodes(b),
        pend ? el("div", { class: "warn-box small" }, `待补充：${b.pending_input.join(", ")}`) : null,
        (b.errors || []).length ? el("div", { class: "warn-box small" }, `执行异常：${b.errors.join(", ")}`) : null));
    }
    view.append(...nodes.filter(Boolean));
    return view;
  }

  // ---------------------------------------------------------------- supplement (need_info)
  function questionInput(q) {
    const label = `${q.label}${q.unit ? `（${q.unit}）` : ""}`;
    if (q.kind === "single_choice" && q.options?.length) {
      return dropdown({ label }, [["", "请选择"], ...q.options.map((o) => [String(o.value), o.label])]);
    }
    if (q.kind === "confirm") return dropdown({ label }, [["", "请选择"], ["yes", "确认"], ["no", "拒绝"]]);
    return el("input", { type: q.kind === "number" ? "number" : "text", placeholder: q.unit ? `单位：${q.unit}` : "" });
  }

  async function openSupplement(runId, caseId, revision) {
    let record;
    try { record = await api(`/api/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}`); } catch (e) { return toast(e.message, true); }
    const o = record.outcome || {};
    const ask = o.ask || o.data?.ask || {};
    const questions = ask.questions || [];
    const inputs = questions.map(questionInput);
    const text = el("textarea", { rows: 3, maxlength: 4000, placeholder: "以用户身份补充信息（可选；也可只填上面的追问字段）" });
    const go = el("button", { class: "btn primary", onclick: async () => {
      const answers = {};
      inputs.forEach((input, i) => { if (input.value !== "") answers[questions[i].id] = input.value; });
      go.disabled = true;
      try {
        const res = await api(`/api/runs/${encodeURIComponent(runId)}/cases/${encodeURIComponent(caseId)}/supplement`,
          { text: text.value.trim(), answers, revision: revision || 1 });
        closeModal();
        toast(`已提交，样本升级为修订 ${res.revision}，新结论将替代旧结论`);
        setTimeout(() => { if (typeof refreshRun === "function") refreshRun(); }, 1200);
      } catch (e) { toast(e.message, true); go.disabled = false; }
    } }, "补充并继续");
    openModal(`补充信息 · ${caseId}（当前修订 ${revision || 1}）`,
      el("div", { class: "small muted" }, `原问题：${record.case.user_input}`),
      el("div", { class: "section-title" }, "Steward 追问"),
      el("div", { class: "reply-text" }, o.reply || o.explanation || "—"),
      ask.intro ? el("div", { class: "small" }, ask.intro) : null,
      el("div", { class: "form" }, ...questions.flatMap((q, i) => field(`${q.label}${q.unit ? `（${q.unit}）` : ""}`, inputs[i])),
        ...field("补充说明", text, "提交后在原业务上下文中继续（同一版本）；旧结论保留在修订历史")),
      el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: closeModal }, "暂不处理"), go));
  }

  // ---------------------------------------------------------------- state (memory & profile)
  function stateView(snap, { editable } = {}) {
    const fields = snap.health?.fields || [];
    const memory = snap.memory || {};
    const rows = [];
    rows.push(el("div", { class: "section-title" }, "健康档案", snap.health?.storage ? chip(snap.health.storage, "muted") : null,
      snap.health?.version !== undefined ? chip(`v${snap.health.version}`, "muted") : null));
    if (!fields.length) rows.push(el("div", { class: "muted" }, "（无档案字段）"));
    for (const f of fields) {
      rows.push(el("div", { class: "kv" }, el("span", {}, f.label),
        el("span", {}, f.value === undefined ? "（仅本机可见）" : (Array.isArray(f.value) ? f.value.join("、") : String(f.value))),
        editable ? el("span", {}, el("button", { class: "btn mini", onclick: () => calibrate("health_field", f.key, f.label, snap.health.version) }, "校准"),
          el("button", { class: "btn mini danger", onclick: () => calibrate("health_field", f.key, f.label, snap.health.version, true) }, "删除")) : null));
    }
    if (snap.observations?.length) {
      rows.push(el("details", {}, el("summary", {}, `指标记录 ${snap.observations.length} 条`),
        ...snap.observations.map((ob) => el("div", { class: "small mono" }, JSON.stringify(ob)))));
    }
    rows.push(el("div", { class: "section-title" }, "Steward 长期记忆"));
    if (!memory.facts?.length) rows.push(el("div", { class: "muted" }, "（无记忆事实）"));
    for (const f of memory.facts || []) {
      rows.push(el("div", { class: "kv" }, el("span", {}, `${f.label}`, chip(f.domain || "", "muted"), chip(f.source || "", "muted")),
        el("span", {}, `${f.value}${f.unit ? ` ${f.unit}` : ""}${f.saved_at ? ` · ${f.saved_at}` : ""}`),
        editable ? el("span", {}, el("button", { class: "btn mini", onclick: () => calibrate("memory_fact", f.key, f.label) }, "校准"),
          el("button", { class: "btn mini danger", onclick: () => calibrate("memory_fact", f.key, f.label, undefined, true) }, "删除")) : null));
    }
    if (memory.declined?.length) rows.push(el("div", { class: "small muted" }, `已拒绝记住（不会从旧对话恢复）：${memory.declined.join("、")}`));
    if (Object.keys(memory.domain_state || {}).length) rows.push(el("div", { class: "small muted" }, `其他持久化状态：${Object.entries(memory.domain_state).map(([k, v]) => `${k}(${Array.isArray(v) ? v.join(",") : ""})`).join("；")}`));
    if (snap.pending_ask) rows.push(el("div", { class: "warn-box" }, `待确认/待补充：${snap.pending_ask.intro || snap.pending_ask.ask_id}`));
    return el("div", {}, ...rows);
  }

  function sampleState(runId, caseId) {
    const box = el("div", {}, el("div", { class: "muted" }, "加载中…"));
    api(`/api/state/sample/${encodeURIComponent(runId)}/${encodeURIComponent(caseId)}`).then((s) => {
      box.replaceChildren(
        el("div", { class: "small muted" }, "隔离的测试状态（不是你的真实资料）。左：样本开始前，右：结束后。"),
        el("div", { class: "kvs" }, chip(s.diff.profile_changed ? "档案有变化" : "档案无变化", s.diff.profile_changed ? "warn" : "muted"),
          chip(s.diff.memory_changed ? "记忆有变化" : "记忆无变化", s.diff.memory_changed ? "warn" : "muted")),
        el("div", { class: "two-col" }, el("div", {}, el("h4", {}, "开始前"), stateView(s.before)), el("div", {}, el("h4", {}, "结束后"), stateView(s.after))));
    }).catch((e) => box.replaceChildren(el("div", { class: "warn-box" }, e.message)));
    return box;
  }

  async function openState() {
    try {
      const s = await api("/api/state/real");
      if (s.error) return openModal("记忆与健康档案", el("div", { class: "warn-box" }, s.error));
      openModal("记忆与健康档案 · 当前用户真实资料",
        el("div", { class: s.persistent ? "warn-box" : "ok-box" }, s.persistent
          ? `数据来源：本机加密存储（${s.storage}，owner=${s.owner}）。默认只读；"校准"需填写用户依据并在弹窗确认，所有操作写审计（只存哈希，不存明文值）。`
          : "当前未配置 HEALTH_DATA_DIR/HEALTH_ENCRYPTION_KEY，显示的是本进程的临时存储。"),
        stateView(s, { editable: true }),
        el("div", { class: "section-title" }, "校准审计"),
        ...(s.audit || []).map((a) => el("div", { class: "small mono" }, `${a.at} ${a.target}.${a.key} ${a.action} · ${a.reason}`)));
    } catch (e) { toast(e.message, true); }
  }

  function calibrate(target, key, label, version, remove) {
    const value = el("input", { type: "text", placeholder: "纠正后的值（列表用逗号分隔）" });
    const reason = el("input", { type: "text", maxlength: 300, placeholder: "用户依据，例如：用户本人确认最新体重" });
    const confirm = el("label", {}, el("input", { type: "checkbox" }), " 我确认这是用户本人的明确纠正（不是为了让样本通过）");
    const go = el("button", { class: `btn ${remove ? "danger" : "primary"}`, onclick: async () => {
      if (!confirm.querySelector("input").checked) return toast("请勾选确认", true);
      go.disabled = true;
      try {
        await api("/api/state/calibrate", { target, key, action: remove ? "remove" : "correct", value: value.value.trim(),
          reason: reason.value.trim(), expected_version: version, confirm: true });
        toast("已校准并记录审计");
        openState();
      } catch (e) { toast(e.message, true); go.disabled = false; }
    } }, remove ? "确认删除" : "确认校准");
    openModal(`${remove ? "删除" : "校准"} · ${label}`,
      el("div", { class: "warn-box" }, "校准真实事实与更新系统代码是两个独立操作；Optimizer 永远不会修改真实资料。"),
      el("div", { class: "form" }, remove ? null : field("新值", value), ...field("理由", reason), confirm),
      el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: openState }, "返回"), go));
  }

  // ---------------------------------------------------------------- Optimizer
  async function startOptimizer(body) {
    try {
      const res = await api("/api/optimizer/start", body);
      toast(`Optimizer 任务 ${res.task_id} 已启动`);
      openTask(res.task_id);
    } catch (e) { toast(e.message, true); }
  }

  const STAGE_TEXT = { queued: "排队", plan: "确定优化目标", workspace: "隔离工作区", patch: "HY4 生成修改", tests: "自动测试", targeted: "定向回归",
    full_train: "完整训练回归", gate: "门禁评估", awaiting_user: "等待用户确认", done: "结束" };

  async function openOptimizer() {
    try {
      const tasks = await api("/api/optimizer/tasks");
      const runs = (state.runs || []).filter((r) => r.state === "done" && r.source !== "acceptance");
      const runSel = dropdown({ label: "来源运行（训练集）" }, runs.map((r) => [r.run_id, `${r.label || r.run_id}（${r.agent} · ${r.version?.version_id || "workspace"}）`]));
      openModal("Optimizer 迭代",
        el("div", { class: "small muted" }, "Optimizer 用 tclaude（模型固定 HY4）只读取训练集/用户样本的 Verifier 总结；在隔离 git worktree 中直接改代码 → 守卫 → 自动测试 → 定向与完整训练回归 → Gate → 弹窗等你确认。不训练、不改模型参数。"),
        el("div", { class: "form" }, ...field("来源运行（训练集）", runSel)),
        el("div", { class: "form-actions" },
          el("button", { class: "btn", onclick: () => openSummary(runSel.value), disabled: !runs.length }, "先看 Verifier 总结"),
          el("button", { class: "btn primary", onclick: () => startOptimizer({ run_id: runSel.value }), disabled: !runs.length }, "开始迭代")),
        el("div", { class: "section-title" }, "任务"),
        ...tasks.map((t) => el("div", { class: "kv clickable", onclick: () => openTask(t.task_id) },
          el("span", { class: "mono" }, t.task_id), el("span", {}, `${t.summary_title || ""}`),
          el("span", {}, chip(STAGE_TEXT[t.stage] || t.stage, t.state === "evaluated" ? "pass" : t.state === "error" ? "fail" : "muted"),
            t.candidate_id ? chip(t.candidate_id, "brand") : null))));
    } catch (e) { toast(e.message, true); }
  }

  function taskProgress(t) {
    const steps = [["plan", "确定目标"], ["workspace", "隔离工作区"], ["patch", "HY4 改代码"], ["tests", "自动测试"]];
    if (t.human_review || (t.target_cases || []).length) steps.push(["targeted", t.human_review ? "重放对比" : "定向回归"]);
    if (t.full_regression) steps.push(["full_train", "完整训练回归"]);
    steps.push(["gate", "门禁评估"], ["awaiting_user", "等待决定"]);
    // Colour the stages the task actually entered (the log is written by _stage), not the terminal state.
    const seen = new Set((t.log || []).map((l) => l.stage));
    if (t.state === "evaluated") seen.add("awaiting_user");
    const finished = ["evaluated", "error", "no_candidate", "interrupted"].includes(t.state);
    const failingTests = Object.entries(t.tests || {}).filter(([, v]) => !v.ok).map(([k]) => k);
    const gateOk = t.gate ? (t.human_review ? t.gate.experimental_ok : (t.gate.release_ok ?? t.gate.experimental_ok)) : null;
    const failedAt = new Set();
    if (failingTests.length) failedAt.add("tests");
    if (gateOk === false) failedAt.add("gate");
    if (["error", "no_candidate", "interrupted"].includes(t.state)) {
      failedAt.add(seen.has(t.stage) ? t.stage : "patch");
    }
    const current = t.stage === "queued" ? 0 : steps.findIndex(([key]) => key === t.stage);
    const labels = { done: "已执行", current: "进行中", failed: "失败", skipped: "未执行", "": "未开始" };
    const nodes = steps.flatMap(([key, label], i) => {
      const cls = failedAt.has(key) ? "failed" : seen.has(key) ? "done"
        : !finished && i === current ? "current" : finished ? "skipped" : "";
      return [el("span", { class: `progress-step ${cls}`, title: `${label}：${labels[cls]}` },
        el("span", { class: "progress-dot" }), label),
      i < steps.length - 1 ? el("span", { class: "progress-arrow" }, "›") : null];
    }).filter(Boolean);
    const notes = [];
    if (failingTests.length) notes.push(`自动测试失败：${failingTests.join("、")}`);
    if (gateOk === false) notes.push("门禁未通过，候选不能更新实验版");
    const skipped = steps.filter(([key]) => !seen.has(key)).map(([, label]) => label);
    if (finished && skipped.length) notes.push(`未执行：${skipped.join("、")}`);
    return el("div", {}, el("div", { class: "progress" }, ...nodes),
      notes.length ? el("div", { class: "progress-note" }, notes.join(" · ")) : null);
  }

  async function openTask(taskId, isCurrent = () => true, onError = (e) => toast(e.message, true)) {
    let t;
    try { t = await api(`/api/optimizer/tasks/${encodeURIComponent(taskId)}`); }
    catch (e) { if (isCurrent()) onError(e); return; }
    if (!isCurrent()) return;
    const report = t.report || {};
    const nodes = [
      el("div", { class: "kvs" }, chip(STAGE_TEXT[t.stage] || t.stage, "brand"), chip(`父版本 ${t.parent_version}`, "muted"),
        t.candidate_version ? chip(`候选 ${t.candidate_version}`, "warn") : null,
        chip(t.user_batch ? `用户 batch ${t.user_batch}` : `来源 ${t.source_run}`, "muted")),
      taskProgress(t),
      el("div", { class: "section-title" }, "过程"),
      ...(t.log || []).map((l) => el("div", { class: "small mono" }, `${l.at} [${STAGE_TEXT[l.stage] || l.stage}] ${l.message}`)),
    ];
    const modelCalls = (t.model_requests || []).filter(m => m.model_called);
    if (modelCalls.length) nodes.push(el("details", {}, el("summary", {}, `HY4 请求（${modelCalls.length} 次）`),
      ...modelCalls.map((m, i) => el("div", { class: "small mono" },
        `#${i + 1} · ${(m.request_bytes / 1000).toFixed(1)} KB · ${m.seconds ?? "—"} 秒${m.error ? ` · ${m.error}` : ""}`))));
    if (t.plan?.length) {
      const text = { pending: "待处理", generating: "生成中", proposed: "已提案", no_patch: "无修改", not_attempted: "未尝试",
        fixed: "已修复", partially_fixed: "部分修复", unresolved: "未修复" };
      const counts = {};
      for (const item of t.plan) counts[item.state] = (counts[item.state] || 0) + 1;
      nodes.push(el("div", { class: "section-title" }, `训练集优化清单（${t.plan.length} 簇 · 来源 ${t.plan_batches} 批）`),
        el("div", { class: "kvs" }, ...Object.entries(counts).map(([k, v]) => chip(`${text[k] || k} ${v}`,
          ["fixed"].includes(k) ? "pass" : ["unresolved", "no_patch"].includes(k) ? "fail" : "muted"))),
        t.review_only_count ? el("div", { class: "small muted" }, `另有 ${t.review_only_count} 个问题簇（基础设施/数据/判分不确定）只供人工复核，不交给 Optimizer。`) : null,
        ...t.plan.map((item, i) => el("div", { class: "kv" },
          el("span", { class: "mono" }, `#${i + 1}`),
          el("span", {}, `${item.module_label} / ${item.dimension} / ${item.ability || "—"} · ${item.target_count} 条 · ${(item.batch_ids || []).length} 批`),
          chip(text[item.state] || item.state, ["fixed"].includes(item.state) ? "pass" : ["unresolved", "no_patch"].includes(item.state) ? "fail" : "muted"),
          item.fixed != null ? el("span", { class: "small" }, `修复 ${item.fixed}/${item.target_count}`) : null,
          item.reason ? el("span", { class: "small warn-text" }, item.reason) : null)));
    }
    if (t.error) nodes.push(el("div", { class: "warn-box" }, t.error));
    for (const a of t.attempts || []) {
      nodes.push(el("details", {}, el("summary", {}, `尝试 ${a.attempt}：${a.changed_paths.length} 个文件 · ${a.guard.blocked ? "被守卫拦截" : "守卫通过"}`),
        el("div", { class: "small" }, `假设：${a.proposal?.hypothesis || "—"}`),
        ...(a.proposal?.errors || []).map((x) => el("div", { class: "small fail-text" }, x)),
        ...[...a.guard.scope, ...a.guard.hard].map((x) => el("div", { class: "small fail-text" }, `✗ ${x}`)),
        ...a.guard.review.map((x) => el("div", { class: "small warn-text" }, `! ${x}`))));
    }
    if (report.summary) {
      nodes.push(el("div", { class: "section-title" }, "修改内容总结"), el("pre", { class: "summary-text" }, report.summary));
      nodes.push(el("div", { class: "section-title" }, "修改清单（来自实际 diff）"),
        ...report.changes.map((c) => el("div", { class: "kv" }, el("span", { class: "mono" }, c.path),
          el("span", {}, `${c.module} · ${c.kind} · +${c.added}/-${c.removed}${c.functions.length ? ` · ${c.functions.join("；")}` : ""}`))));
      if (!report.consistency.consistent) nodes.push(el("div", { class: "warn-box" }, `声明与实际不一致：未声明的修改 ${report.consistency.changed_not_claimed.join(", ")}`));
      nodes.push(el("div", { class: "section-title" }, "流程图：修改前"), renderFlow(report.flowcharts.before),
        el("div", { class: "section-title" }, "流程图：修改后（橙色为改动模块）"), renderFlow(report.flowcharts.after));
      if (report.flowcharts.memory) nodes.push(el("div", { class: "section-title" }, "档案/记忆处理流程"), renderFlow(report.flowcharts.memory));
    }
    if (t.targeted) nodes.push(el("div", { class: "section-title" }, "定向回归"), el("div", {}, `修复 ${t.targeted.fixed.length} · 仍失败 ${t.targeted.still_failing.length} · 新增失败 ${t.targeted.regressed.length}`));
    if (t.tests) nodes.push(el("div", { class: "section-title" }, "自动测试"), ...Object.entries(t.tests).map(([k, v]) =>
      el("details", {}, el("summary", {}, chip(v.ok ? "通过" : "失败", v.ok ? "pass" : "fail"), ` ${k} · ${v.seconds}s`), el("pre", {}, v.tail || ""))));
    if (t.replay) nodes.push(replayBox(t.replay));
    if (t.gate) nodes.push(el("div", { class: "section-title" }, "Gate 检查清单"), gateList(t.gate));
    if (t.candidate_id && t.state === "evaluated") nodes.push(el("div", { class: "form-actions" }, el("button", { class: "btn primary", onclick: () => openDecision(t.candidate_id) }, "查看 diff 并决定")));
    const view = el("div", {});
    const stillViewing = () => view.isConnected && !$("modal").classList.contains("hidden");
    let timer;
    let loading = false;
    const refreshTask = async () => {
      if (!stillViewing() || loading) return;
      clearTimeout(timer);
      loading = true;
      refresh.disabled = true;
      try { await openTask(taskId, stillViewing); }
      finally { loading = false; refresh.disabled = false; }
    };
    const refresh = el("button", { class: "btn", onclick: refreshTask }, "刷新");
    view.append(el("div", { class: "form-actions" }, refresh), ...nodes);
    openModal(`Optimizer 任务 ${taskId}`, view);
    if (t.state === "running" || t.state === "queued") timer = setTimeout(refreshTask, 4000);
  }

  // ---------------------------------------------------------------- candidate decision
  function replayBox(replay) {
    const text = { pass: ["通过", "pass"], fail: ["未通过", "fail"], inconclusive: ["待定", "warn"] };
    const mark = (row, verdict = row?.verdict) => {
      const [label, kind] = text[verdict] || ["未比较", "muted"];
      return chip(label, kind);
    };
    const base = Object.fromEntries((replay.baseline_rows || []).map((r) => [r.case_id, r]));
    const cand = Object.fromEntries((replay.candidate_rows || []).map((r) => [r.case_id, r]));
    const ids = [...new Set([...Object.keys(base), ...Object.keys(cand)])];
    return el("div", {},
      el("div", { class: "section-title" }, "重放对比"),
      el("div", { class: "small muted" },
        `同一批审定的对话在父版本 ${replay.parent_version || "?"} 与候选 ${replay.candidate_version || "?"} 上各跑一遍：` +
        `修复 ${(replay.fixed || []).length} 条，退化 ${(replay.regressed || []).length} 条，仍失败 ${(replay.still_failing || []).length} 条`),
      ...ids.map((id) => {
        const row = cand[id] || base[id] || {};
        const failed = (row.checks || []).filter((c) => c.passed === false);
        const humanBaseline = base[id]?.human_verdict;
        return [
          el("div", { class: "replay-row" },
            el("span", { class: "mono" }, id),
            el("span", {}, (base[id]?.question || row.question || "").slice(0, 60) || "—"),
            el("span", { class: "replay-verdict" },
              humanBaseline ? el("span", { class: "muted" }, "人工 ") : el("span", { class: "muted" }, "判分 "),
              mark(base[id], humanBaseline || base[id]?.verdict),
              el("span", { class: "muted" }, " → "), mark(cand[id])),
            el("span", { class: "small muted" }, (row.explanation || "").slice(0, 90),
              el("button", { class: "btn mini", style: "margin-left:8px",
                onclick: () => openReplayCase(id, base[id], cand[id], replay) }, "对比全文"))),
          (row.cause || failed.length) ? el("div", { class: "replay-reason" },
            row.cause ? el("div", { class: "small" }, `判分原因：${row.cause}`) : null,
            ...failed.map((c) => el("div", { class: "small muted" }, `· ${c.item}：${c.detail}`))) : null,
        ];
      }).flat());
  }

  function replayVerdict(row, human) {
    const verdict = human ? (row?.human_verdict || row?.verdict) : row?.verdict;
    const [label, kind] = { pass: ["通过", "pass"], fail: ["未通过", "fail"], inconclusive: ["待定", "warn"] }[verdict]
      || ["未比较", "muted"];
    return chip(label, kind);
  }

  function replayTable(table) {
    const columns = table.columns || [];
    return el("div", { class: "small" },
      table.title ? el("div", { class: "sub-label" }, table.title) : null,
      el("div", { class: "table-scroll" }, el("table", {},
        el("thead", {}, el("tr", {}, ...columns.map((c) => el("th", {}, c.label || c.key)))),
        el("tbody", {}, ...(table.rows || []).map((row) => el("tr", {},
          ...columns.map((c) => el("td", {}, String(row[c.key] ?? "")))))))));
  }

  const REPLAY_COLORS = ["#4f8ef7", "#43d6b5", "#f5a623", "#b678ff", "#ff6b6b"];

  function replayChart(chart) {
    if (!chart || (!chart.series?.length && !chart.items?.length)) return null;
    const box = el("div", { class: "replay-chart" },
      el("div", { class: "sub-label" }, `${chart.title || ""}${chart.unit ? `（${chart.unit}）` : ""}`));
    if (chart.type === "line" && chart.series?.length) {
      const svg = replayLineSvg(chart);
      if (svg) box.append(svg);
      if (chart.series.length >= 2) {
        box.append(el("div", { class: "replay-legend" }, ...chart.series.map((s, i) =>
          el("span", { class: "replay-legend-item" },
            el("span", { class: "replay-swatch", style: `background:${REPLAY_COLORS[i % REPLAY_COLORS.length]}` }),
            el("span", {}, s.label || s.id || "")))));
      }
    } else if (chart.type === "bar" && chart.items?.length) {
      box.append(replayBars(chart));
    } else {
      return null;
    }
    return box;
  }

  function replayLineSvg(chart) {
    const W = 640, H = 220, L = 52, R = 12, T = 12, B = 26;
    const series = (chart.series || []).map((s) => ({
      ...s, points: (s.points || []).filter((p) => Array.isArray(p) && p.length >= 2),
    })).filter((s) => s.points.length);
    const values = series.flatMap((s) => s.points.map((p) => Number(p[1])));
    if (!values.length) return null;
    const min = Math.min(...values), max = Math.max(...values), span = max - min || 1;
    const x = (i, n) => L + (n <= 1 ? 0 : (i / (n - 1)) * (W - L - R));
    const y = (v) => T + (1 - (v - min) / span) * (H - T - B);
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.setAttribute("class", "replay-chart-svg");
    const grid = (value, label) => {
      const line = document.createElementNS(ns, "line");
      line.setAttribute("x1", L); line.setAttribute("x2", W - R);
      line.setAttribute("y1", y(value)); line.setAttribute("y2", y(value));
      line.style.stroke = "var(--line)"; line.setAttribute("stroke-width", "1");
      svg.appendChild(line);
      const text = document.createElementNS(ns, "text");
      text.setAttribute("x", 4); text.setAttribute("y", y(value) + 4);
      text.style.fill = "var(--muted)"; text.setAttribute("font-size", "10");
      text.textContent = label;
      svg.appendChild(text);
    };
    grid(max, max.toLocaleString());
    grid(min, min.toLocaleString());
    series.forEach((s, idx) => {
      const color = REPLAY_COLORS[idx % REPLAY_COLORS.length];
      const path = document.createElementNS(ns, "polyline");
      path.setAttribute("fill", "none");
      path.style.stroke = color;
      path.setAttribute("stroke-width", "1.8");
      path.setAttribute("points", s.points.map((p, i) => `${x(i, s.points.length)},${y(Number(p[1]))}`).join(" "));
      svg.appendChild(path);
    });
    const first = series[0].points[0], last = series[0].points[series[0].points.length - 1];
    const xText = (text, anchor) => {
      const t = document.createElementNS(ns, "text");
      t.setAttribute("x", anchor === "start" ? L : W - R);
      t.setAttribute("y", H - 6);
      t.style.fill = "var(--muted)"; t.setAttribute("font-size", "10");
      t.setAttribute("text-anchor", anchor);
      t.textContent = text;
      svg.appendChild(t);
    };
    xText(String(first[0]), "start");
    xText(String(last[0]), "end");
    return svg;
  }

  function replayBars(chart) {
    const items = (chart.items || []).slice(0, 30);
    const max = Math.max(...items.map((i) => Math.abs(Number(i.value) || 0)), 1);
    return el("div", { class: "replay-bars" }, ...items.map((item) => {
      const value = Number(item.value) || 0;
      const pct = Math.abs(value) / max * 100;
      return el("div", { class: "replay-bar-row" },
        el("span", { class: "replay-bar-name" }, item.label || item.id || ""),
        el("span", { class: "replay-bar-track" },
          el("span", { class: "replay-bar-fill", style: `width:${pct}%;background:${value >= 0 ? "#43d6b5" : "#ff6b6b"}` })),
        el("span", { class: "replay-bar-val" }, `${item.value}${chart.unit || ""}`));
    }));
  }

  function openReplayCase(id, base, cand, replay) {
    const panel = (title, row, human) => el("div", { class: "replay-panel" },
      el("div", { class: "kvs" }, chip(title, "muted"), replayVerdict(row, human)),
      el("pre", { class: "summary-text replay-answer" }, (row?.explanation || "（没有回答）")),
      ...(row?.charts || []).map(replayChart).filter(Boolean),
      ...(row?.tables || []).map(replayTable));
    openModal(`重放对比 · ${id}`,
      el("div", { class: "small" }, base?.question || cand?.question || ""),
      el("div", { class: "replay-compare" },
        panel(`父版本 ${replay.parent_version || "?"}`, base, true),
        panel(`候选 ${replay.candidate_version || "?"}`, cand, false)),
      cand?.cause ? el("div", { class: "small muted" }, `判分原因：${cand.cause}`) : null);
  }

  async function openDecision(candidateId) {
    let c;
    try { c = await api(`/api/candidates/${encodeURIComponent(candidateId)}`); } catch (e) { return toast(e.message, true); }
    api(`/api/candidates/${encodeURIComponent(candidateId)}/seen`, {}).catch(() => {});
    rsi.notified.add(candidateId);
    const gate = c.gate || {};
    const reason = el("input", { type: "text", maxlength: 200, placeholder: "可选：决定理由" });
    const reviewed = el("label", {}, el("input", { type: "checkbox" }), " 我已查看 diff 与检查清单（含存储/授权相关提示）");
    const decide = (action, mode) => async () => {
      if (action === "update" && !reviewed.querySelector("input").checked) return toast("请先勾选已查看", true);
      try {
        const res = await api(`/api/candidates/${encodeURIComponent(candidateId)}/decide`,
          { action, mode, evaluated_commit: c.commit, reason: reason.value.trim(), confirm: true });
        closeModal();
        toast(action === "update" ? `已切换${mode === "approved" ? "正式" : "实验"}版本 → ${res.pointers[mode]}（新会话生效，进行中的会话继续使用旧版本）` : "已记录决定，当前版本不变");
        refreshStatus();
      } catch (e) { toast(e.message, true); }
    };
    const report = c.report || {};
    openModal(`候选 ${candidateId} · ${c.parent || "?"} → ${c.version_id || "?"} · 是否更新？`,
      el("div", { class: "kvs" }, chip(`父版本 ${c.parent}`, "muted"), chip(`候选版本 ${c.version_id || "—"}`, "warn"), chip(`commit ${(c.commit || "").slice(0, 10)}`, "muted"),
        chip(gate.experimental_ok ? "可实验更新" : "未满足实验更新条件", gate.experimental_ok ? "pass" : "fail"),
        chip(gate.release_ok ? "可正式更新" : "正式发布门禁未满足", gate.release_ok ? "pass" : "warn")),
      el("div", { class: "small muted" }, "更新只切换版本指针：新会话/新运行使用新版本，正在进行的会话继续使用旧版本；HY4 模型与参数不变；可随时确认回滚。"),
      report.summary ? el("pre", { class: "summary-text" }, report.summary) : null,
      el("div", { class: "section-title" }, "Gate 检查清单"), gateList(gate),
      c.replay ? replayBox(c.replay) : null,
      c.replay && !gate.replay
        ? el("div", { class: "warn-box" }, "重放已经跑过，对比见上方；清单里“没有重放基线”是旧版程序留下的记录。")
        : null,
      report.flowcharts ? el("details", {}, el("summary", {}, "修改前后流程图"), renderFlow(report.flowcharts.before), renderFlow(report.flowcharts.after)) : null,
      el("details", { open: true }, el("summary", {}, "diff"), renderDiff(c.diff)),
      el("div", { class: "form" }, ...field("理由", reason), reviewed),
      el("div", { class: "form-actions" },
        c.review_id ? el("button", { class: "btn", onclick: () => {
          closeModal();
          location.hash = `#admin/${c.review_id}`;
          window.ADMIN?.show?.();
        } }, "查看这次审定") : null,
        el("button", { class: "btn danger", onclick: decide("discard") }, "丢弃候选"),
        el("button", { class: "btn", onclick: decide("keep") }, "保持当前版本"),
        el("button", { class: "btn primary", disabled: !gate.experimental_ok || c.decision, onclick: decide("update", "experimental") }, "实验更新"),
        el("button", { class: "btn primary", disabled: !gate.release_ok || c.decision, onclick: decide("update", "approved") }, "正式更新")));
  }

  // ---------------------------------------------------------------- versions
  async function openVersions() {
    let v;
    try { v = await api("/api/versions"); } catch (e) { return toast(e.message, true); }
    const kindText = { approved: "批准", experimental: "实验", candidate: "候选", rejected: "已拒绝" };
    const rows = v.tree.map((x) => el("div", { class: `version-row${x.current.length ? " current" : ""}` },
      el("span", { class: "mono" }, x.version_id), chip(kindText[x.kind] || x.kind, x.kind === "approved" ? "pass" : x.kind === "rejected" ? "muted" : "warn"),
      ...x.current.map((m) => chip(m === "approved" ? "当前批准" : "当前实验", "brand")),
      el("span", { class: "small muted" }, `← ${x.parent || "—"} · ${x.commit} · ${x.created_at}`),
      el("span", { class: "small" }, x.summary || ""),
      el("span", {},
        x.parent ? el("button", { class: "btn mini", onclick: () => showVersionDiff(x.version_id) }, "diff") : null,
        x.parent ? el("button", { class: "btn mini", onclick: () => applyVersion(x) }, "应用并重启") : null,
        !x.current.includes("approved") && ["approved", "experimental"].includes(x.kind) || x.version_id === "v0" && !x.current.includes("approved")
          ? el("button", { class: "btn mini", onclick: () => openRollback(x.version_id, v.pointers.approved) }, "回滚到此") : null)));
    openModal("版本中心",
      el("div", { class: "kvs" }, chip(`批准版 ${v.pointers.approved}`, "pass"), chip(`实验版 ${v.pointers.experimental || "无"}`, "warn"), el("span", { class: "small muted" }, v.model_note)),
      el("div", { class: "form-actions" },
        el("button", { class: "btn primary", onclick: openWorkspaceSwitch }, "切换工作区版本"),
        el("button", { class: "btn", onclick: openRegisterWorkspace }, "登记当前工作区为新版本")),
      el("div", { class: "section-title" }, "迭代树"), ...rows,
      el("div", { class: "section-title" }, "审计"),
      ...v.audit.map((a) => el("div", { class: "small mono" }, `${a.at} ${a.action} ${a.from_version || ""}→${a.to_version || a.version_id || a.candidate_id || ""} ${a.reason || ""}`)));
  }

  async function openWorkspaceSwitch() {
    let v;
    try { v = await api("/api/versions"); } catch (e) { return toast(e.message, true); }
    const kindText = { approved: "批准", experimental: "实验", candidate: "候选", rejected: "已拒绝" };
    const pick = dropdown({ label: "目标版本", value: v.pointers.experimental || v.pointers.approved },
      v.tree.map((x) => [x.version_id, `${x.version_id}（${kindText[x.kind] || x.kind}${x.current.length ? " · 当前" + x.current.join("/") : ""}）`]));
    const go = el("button", { class: "btn danger", onclick: async () => {
      go.disabled = true;
      go.textContent = "正在切换…";
      try {
        const res = await api("/api/workspace/switch", { version_id: pick.value, confirm: true });
        closeModal();
        toast(`工作区已切到 ${res.version_id}（${res.files.length} 个文件）；旧工作区备份在 ${res.backup_ref}，正在重启…`);
        const restart = await api("/api/restart", { confirm: true });
        await waitForRestart(restart.console);
      } catch (e) {
        go.disabled = false;
        go.textContent = "确认切换并重启";
        toast(e.message, true);
      }
    } }, "确认切换并重启");
    openModal("切换工作区版本",
      el("div", { class: "warn-box" },
        "工作区代码会被完整替换成所选版本；当前未提交的改动会先备份到 refs/rsi/workspace-backup/ 下，可随时恢复；然后重启测试台和控制台。"),
      el("div", { class: "form" }, ...field("目标版本", pick)),
      el("div", { class: "form-actions" },
        el("button", { class: "btn", onclick: () => showVersionDiff(pick.value) }, "先看 diff"),
        el("button", { class: "btn", onclick: openVersions }, "取消"), go));
  }

  function openRegisterWorkspace() {
    const summary = el("input", { type: "text", maxlength: 200, placeholder: "这一版做了什么（可选）" });
    const go = el("button", { class: "btn danger", onclick: async () => {
      go.disabled = true;
      go.textContent = "正在登记…";
      try {
        const res = await api("/api/workspace/register", { confirm: true, summary: summary.value.trim() });
        closeModal();
        toast(`已把当前工作区登记为 ${res.version_id}，并设为实验版；RSI 和按版本运行现在都用它`);
        openVersions();
      } catch (e) {
        go.disabled = false;
        go.textContent = "确认登记并设为实验版";
        toast(e.message, true);
      }
    } }, "确认登记并设为实验版");
    openModal("登记当前工作区为新版本",
      el("div", { class: "warn-box" },
        "会把当前工作区（含未提交修改）快照成一个新版本，并把实验版指针移到它；"
        + "不改动工作区文件，也不重启服务。之后 RSI 和按版本运行的测试台都会用这份代码。"),
      el("div", { class: "form" }, ...field("版本说明", summary)),
      el("div", { class: "form-actions" },
        el("button", { class: "btn", onclick: openVersions }, "取消"), go));
  }

  function applyVersion(x) {
    const go = el("button", { class: "btn danger", onclick: async () => {
      go.disabled = true;
      go.textContent = "正在应用…";
      try {
        await api(`/api/versions/${encodeURIComponent(x.version_id)}/apply`, { confirm: true });
        const restart = await api("/api/restart", { confirm: true });
        closeModal();
        await waitForRestart(restart.console);
      } catch (e) {
        go.disabled = false;
        go.textContent = "确认应用并重启";
        toast(e.message, true);
      }
    } }, "确认应用并重启");
    openModal(`应用 ${x.version_id} 到工作区`,
      el("div", { class: "warn-box" },
        `会把 ${x.version_id} 相对 ${x.parent} 的代码 diff 应用到当前工作区，然后重启测试台（8765）和控制台（8766）。`
        + "工作区里未提交的改动如果和它冲突，会拒绝应用、不改任何文件。"),
      x.summary ? el("div", { class: "small muted" }, x.summary) : null,
      el("div", { class: "form-actions" },
        el("button", { class: "btn", onclick: () => showVersionDiff(x.version_id) }, "先看 diff"),
        el("button", { class: "btn", onclick: openVersions }, "取消"), go));
  }

  async function showVersionDiff(versionId) {
    try {
      const d = await api(`/api/versions/${encodeURIComponent(versionId)}/diff`);
      openModal(`版本 ${versionId} 相对父版本的 diff`, el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: openVersions }, "返回")), renderDiff(d.diff));
    } catch (e) { toast(e.message, true); }
  }

  function openRollback(target, current) {
    const reason = el("input", { type: "text", maxlength: 200, placeholder: "回滚理由" });
    const go = el("button", { class: "btn danger", onclick: async () => {
      try {
        await api("/api/versions/rollback", { target, mode: "approved", reason: reason.value.trim(), confirm: true });
        toast(`已回滚批准版本 ${current} → ${target}（新会话生效）`);
        openVersions();
      } catch (e) { toast(e.message, true); }
    } }, "确认回滚");
    openModal("确认回滚",
      el("div", { class: "warn-box" }, `批准版本 ${current} → ${target}。只恢复 Agent 代码/提示词/协作与记忆策略；不还原真实健康档案和记忆数据，不改 HY4 模型或参数；进行中的会话继续使用旧版本。`),
      el("div", { class: "form" }, ...field("理由", reason)),
      el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: openVersions }, "取消"), go));
  }

  // ---------------------------------------------------------------- user conversations (stage B)
  async function openConversations() {
    let data;
    try { data = await api("/api/conversations"); } catch (e) { return toast(e.message, true); }
    const b = data.batch;
    openModal("用户对话 · 阶段B 测试/持续改进",
      el("div", { class: "small muted" }, "你只与 Steward 对话（使用当前批准版本，会话开始后版本固定）。系统自动把消息划分成问题样本：同一问题的追问合并，话题转换另起样本。反馈可选；不反馈且成功则不记录，失败则自动判失败并由 Verifier 分析。"),
      el("div", { class: "kvs" }, chip(`待入 batch ${b.ready}/${b.batch_size}`, b.due ? "pass" : "muted"), chip(`待复核分组 ${b.needs_review}`, b.needs_review ? "warn" : "muted")),
      el("div", { class: "form-actions" },
        el("button", { class: "btn primary", onclick: newConversation }, "新会话"),
        el("button", { class: "btn", disabled: !b.ready, onclick: () => makeBatch(!b.due) }, b.due ? "生成用户 batch 总结" : "样本不足，仅诊断生成")),
      el("div", { class: "section-title" }, "最近会话"),
      ...data.sessions.map((s) => el("div", { class: "kv clickable", onclick: () => openSession(s.session_id) },
        el("span", { class: "mono" }, s.session_id), el("span", {}, `${s.version_id} · ${s.episodes} 个问题 · ${s.created_at}`), chip(s.closed ? "已结束" : "进行中", s.closed ? "muted" : "pass"))),
      el("div", { class: "section-title" }, "用户 batch"),
      ...b.batches.map((id) => el("div", { class: "kv clickable", onclick: () => openUserBatch(id) }, el("span", { class: "mono" }, id))));
  }

  async function makeBatch(force) {
    try { const s = await api("/api/user-batches", { force }); openUserBatch(s.batch_id); } catch (e) { toast(e.message, true); }
  }

  async function openUserBatch(id) {
    try {
      const s = await api(`/api/user-batches/${encodeURIComponent(id)}`);
      const view = renderSummary("", { round: { ...s, complete: true, by_module: {}, coverage: s.coverage || { uncovered: [] }, pending_input: [] }, batches: [] });
      view.querySelector(".form-actions")?.replaceChildren(el("button", { class: "btn primary", disabled: !s.clusters.length,
        onclick: () => startOptimizer({ user_batch: id }) }, "交给 Optimizer 迭代"));
      openModal(`用户 batch ${id}${s.low_sample ? "（样本不足，仅诊断）" : ""}`, view);
    } catch (e) { toast(e.message, true); }
  }

  async function newConversation() {
    try { const s = await api("/api/conversations", {}); openSession(s.session_id); } catch (e) { toast(e.message, true); }
  }

  async function openSession(sessionId) {
    let s;
    try { s = await api(`/api/conversations/${encodeURIComponent(sessionId)}`); } catch (e) { return toast(e.message, true); }
    rsi.conv = sessionId;
    const log = el("div", { class: "conv-log" });
    for (const ep of s.episodes) {
      if (ep.purged) { log.append(el("div", { class: "small muted" }, `${ep.episode_id}：已按保留策略删除`)); continue; }
      log.append(episodeCard(ep));
    }
    const lastAsk = [...s.episodes].reverse().find((e) => !e.sealed && e.pending_ask)?.pending_ask;
    const askBox = el("div", {});
    if (lastAsk?.questions?.length) {
      const inputs = lastAsk.questions.map(questionInput);
      askBox.append(el("div", { class: "ask-card" }, el("div", { class: "small" }, lastAsk.intro || "Steward 需要补充："),
        el("div", { class: "form" }, ...lastAsk.questions.flatMap((q, i) => field(q.label, inputs[i]))),
        el("button", { class: "btn primary", onclick: () => {
          const answers = {};
          inputs.forEach((input, i) => { if (input.value !== "") answers[lastAsk.questions[i].id] = input.value; });
          send(sessionId, { answers, ask_id: lastAsk.ask_id });
        } }, "提交回答")));
    }
    const input = el("textarea", { rows: 2, maxlength: 4000, placeholder: "以用户身份对 Steward 说…", disabled: s.closed });
    const sendBtn = el("button", { class: "btn primary", disabled: s.closed, onclick: () => send(sessionId, { text: input.value.trim() }) }, "发送");
    input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendBtn.click(); } });
    openModal(`会话 ${sessionId} · 版本 ${s.version_id}`,
      el("div", { class: "form-actions" },
        el("button", { class: "btn", onclick: openConversations }, "返回"),
        el("button", { class: "btn", onclick: () => openConvState(sessionId) }, "本会话临时上下文"),
        el("button", { class: "btn danger", disabled: s.closed, onclick: async () => {
          try { await api(`/api/conversations/${encodeURIComponent(sessionId)}/end`, {}); openSession(sessionId); } catch (e) { toast(e.message, true); }
        } }, "结束会话")),
      log, askBox, el("div", { class: "conv-input" }, input, sendBtn));
    log.scrollTop = log.scrollHeight;
  }

  async function send(sessionId, body) {
    if (!body.text && !body.answers) return;
    toast("Steward 处理中…");
    try {
      const r = await api(`/api/conversations/${encodeURIComponent(sessionId)}/turn`, body);
      if (r.boundary.action === "new_problem" && r.sealed.length) toast("识别为新问题，已封存上一个问题样本");
      if (r.boundary.action === "uncertain") toast("分组不确定，已标记待复核", true);
      openSession(sessionId);
    } catch (e) { toast(e.message, true); }
  }

  function episodeCard(ep) {
    const verdictChip = ep.verdict ? chip(VERDICT_TEXT[ep.verdict] || ep.verdict, ep.verdict) : chip(ep.sealed ? "已封存" : "进行中", "muted");
    const turns = (ep.turns || []).map((t) => el("div", { class: `conv-turn ${t.role}` },
      el("div", { class: "role" }, t.role === "user" ? "用户" : `Steward · ${t.status || ""}`),
      el("div", { class: "reply-text" }, t.text || (t.answers && Object.keys(t.answers).length ? JSON.stringify(t.answers) : ""))));
    const fb = ep.feedback;
    const reason = el("input", { type: "text", maxlength: 1000, placeholder: "原因（可选）" });
    const improve = el("input", { type: "text", maxlength: 1000, placeholder: "改进点（可选）" });
    const rate = (rating) => async () => {
      try {
        await api(`/api/conversations/episodes/${encodeURIComponent(ep.episode_id)}/feedback`, { rating, reason: reason.value.trim(), improvement: improve.value.trim() });
        toast("已记录反馈");
        if (rsi.conv) openSession(rsi.conv);
      } catch (e) { toast(e.message, true); }
    };
    return el("div", { class: "episode" },
      el("div", { class: "episode-head" }, el("span", { class: "mono" }, ep.episode_id), el("span", {}, ep.goal_summary || ""), verdictChip,
        ep.needs_review ? el("button", { class: "btn mini", onclick: async () => {
          const goal = prompt("确认/修改问题目标摘要", ep.goal_summary || "");
          if (goal === null) return;
          try { await api(`/api/conversations/episodes/${encodeURIComponent(ep.episode_id)}/calibrate`, { goal_summary: goal, reviewed: true }); if (rsi.conv) openSession(rsi.conv); } catch (e) { toast(e.message, true); }
        } }, "分组待复核") : null,
        ep.auto_failed ? chip("未反馈·自动判失败", "fail") : null,
        ep.attribution ? chip(ep.attribution, "muted") : null),
      ...turns,
      ep.cause ? el("div", { class: "small muted" }, `Verifier：${ep.cause}`) : null,
      el("div", { class: "feedback" }, fb ? chip(`反馈：${({ usable: "可用", unusable: "不可用", skip: "跳过" })[fb.rating]}${fb.reason ? " · " + fb.reason : ""}`, fb.rating === "unusable" ? "fail" : "muted") : null,
        reason, improve,
        el("button", { class: "btn mini", onclick: rate("usable") }, "可用"),
        el("button", { class: "btn mini danger", onclick: rate("unusable") }, "不可用"),
        el("button", { class: "btn mini", onclick: rate("skip") }, "跳过")));
  }

  async function openConvState(sessionId) {
    try {
      const s = await api(`/api/state/conversation/${encodeURIComponent(sessionId)}`);
      openModal(`会话临时上下文 · ${sessionId}`, el("div", { class: "small muted" }, `隔离状态（版本 ${s.version_id}），不是真实资料。`), stateView(s),
        el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: () => openSession(sessionId) }, "返回")));
    } catch (e) { toast(e.message, true); }
  }

  // ---------------------------------------------------------------- data audit (P0)
  const ACTION_TEXT = { rewrite_text: "改写为纯文本", needs_manual_repair: "待人工补图/改写", dropped: "剔除", rewritten: "改写", kept: "保留" };

  function auditView(a) {
    const nodes = [];
    const before = a.before || {};
    nodes.push(el("div", { class: "kvs" },
      chip(a.frozen ? "已冻结" : "未冻结", a.frozen ? "pass" : "warn"),
      a.dry_run ? chip("修复预览（未写入）", "warn") : null,
      chip(`来源 ${a.source} → ${a.dataset}`, "muted"), chip(a.audit_version || "旧版审计", "muted")),
      el("div", { class: "small muted" }, a.frozen_note || ""));
    nodes.push(el("div", { class: "cards" }, ...[
      ["原有效用例", before.total], ["训练（修复前→后）", `${before.by_split?.train ?? "?"} → ${a.train_effective}`],
      ["独立验收", a.acceptance_effective], ["同族变体验收", a.acceptance_cross_family_variants ?? "—"],
      ["验收无族交叉", a.acceptance_no_family_overlap ?? "—"], ["与验收同族的训练样本", a.train_family_siblings ?? before.cross_split_train_cases],
      ["跨分集族", (a.families || []).length || before.cross_split_families], ["图片模式变化", Object.entries(a.media_mode_changes || {}).map(([k, v]) => `${k} ${v}`).join("；") || "—"],
    ].map(([k, v]) => el("div", { class: "card" }, el("div", { class: "k" }, k), el("div", { class: "v" }, String(v ?? "—"))))));
    nodes.push(el("div", { class: "small muted" }, "策略：", Object.values(a.policy || {}).filter((v) => typeof v === "string").join("；"),
      "。同族训练样本保留、只做标记；验收访问控制独立于同族关系。"));

    nodes.push(el("div", { class: "section-title" }, `缺图修复（逐 ID，${(a.changes || []).length} 条）`));
    for (const c of a.changes || []) {
      nodes.push(el("div", { class: "issue" },
        el("div", { class: "issue-title" }, el("span", { class: "mono" }, c.case_id), chip(c.split === "test" ? "验收" : "训练", c.split === "test" ? "info" : "muted"),
          chip(ACTION_TEXT[c.action] || c.action, c.action === "needs_manual_repair" ? "warn" : "brand"), c.reviewed ? chip("人工审定", "pass") : chip("待审核", "warn")),
        c.reason ? el("div", { class: "small" }, c.reason) : null,
        c.before ? el("div", { class: "two-col" },
          el("div", {}, el("div", { class: "small muted" }, "修改前"), el("div", { class: "small" }, c.before.user_input), el("div", { class: "small muted mono" }, `路径 ${c.before.expected_path || "—"} · 图片 ${c.before.image_file || "—"}`)),
          el("div", {}, el("div", { class: "small muted" }, "修改后"), el("div", { class: "small" }, c.after.user_input), el("div", { class: "small muted mono" }, `路径 ${c.after.expected_path || "—"} · 纯文本`))) : null,
        (c.removed_clauses || []).length ? el("div", { class: "small warn-text" }, `移除识图专属断言：${c.removed_clauses.join("；")}`) : null,
        c.reference_changed ? el("div", { class: "small muted" }, "训练参考回答中的「截图识别」表述已同步改为文本表述") : null));
    }
    nodes.push(el("div", { class: "section-title" }, `剔除（${(a.dropped || []).length} 条，按实际 ID 计数）`));
    for (const d of a.dropped || []) {
      nodes.push(el("div", { class: "kv" }, el("span", { class: "mono" }, d.case_id), el("span", { class: "small" }, d.reason)));
    }
    if ((a.needs_manual_repair || []).length) {
      nodes.push(el("div", { class: "issue" }, el("div", { class: "issue-title warn-text" }, "待人工修复的验收样本（版本未冻结，验收运行被阻止）"), a.needs_manual_repair.join("，")));
    }

    const cov = a.ability_coverage || {};
    nodes.push(el("div", { class: "section-title" }, "最终能力覆盖"),
      el("div", { class: "kvs" }, ...Object.entries(cov.after || {}).map(([ab, v]) => chip(`${ab} 训练${v.train}/验收${v.acceptance}`, (cov.train_changed || {})[ab] ? "warn" : "muted"))),
      el("div", { class: "small muted" }, `训练数量变化：${Object.entries(cov.train_changed || {}).map(([k, [b, n]]) => `${k} ${b}→${n}`).join("；") || "无"}；无训练样本的能力：${(cov.abilities_without_train || []).join("、") || "无"}；无验收样本的能力：${(cov.abilities_without_acceptance || []).join("、") || "无"}`));

    const ref = a.reference_column || {};
    nodes.push(el("div", { class: "section-title" }, "参考列权限"),
      el("div", { class: "kv" }, el("span", {}, `验收参考列：非空 ${ref.acceptance_nonempty ?? before.test_reference_nonempty ?? "?"} 条（其中占位说明 ${ref.acceptance_placeholder ?? "?"} 条）`), el("span", { class: "small" }, ref.acceptance_access || "acceptance_only")),
      el("div", { class: "kv" }, el("span", {}, `训练参考列：非空 ${ref.train_nonempty ?? "?"} 条`), el("span", { class: "small" }, ref.train_access || "optimizer_visible")));

    const ex = a.exposure || {};
    nodes.push(el("div", { class: "section-title" }, "独立性 / 直接暴露检查"),
      el("div", { class: "kvs" }, chip(ex.status === "no_direct_exposure_found" ? "未发现直接暴露" : ex.status ? "疑似直接暴露" : "未检查", ex.status === "no_direct_exposure_found" ? "pass" : "warn"),
        chip(`扫描 Agent 代码/提示词 ${ex.scanned_files ?? 0} 个文件`, "muted"), chip(`验收运行 ${ex.acceptance_runs ?? 0} 次`, "muted"),
        chip(`来自验收的优化任务 ${(ex.optimizer_tasks_from_acceptance || []).length}`, (ex.optimizer_tasks_from_acceptance || []).length ? "fail" : "muted")),
      el("div", { class: "small muted" }, ex.note || ""));
    for (const h of ex.direct_hits || []) nodes.push(el("div", { class: "kv" }, el("span", { class: "mono" }, `${h.case_id} · ${h.kind}`), el("span", { class: "small mono" }, h.file)));
    if ((ex.train_acceptance_same_text || []).length) {
      nodes.push(el("div", { class: "small" }, "训练与验收用户输入完全相同（已记录，不剔除）：",
        ex.train_acceptance_same_text.map((d) => `${d.acceptance} ↔ ${d.train.join("/")}`).join("；")));
    }

    nodes.push(el("details", {}, el("summary", {}, `跨分集同族（${(a.families || []).length} 族，保留不隔离）`),
      ...(a.families || []).map((f) => el("div", { class: "kv" }, el("span", { class: "mono" }, f.family_id), el("span", { class: "small mono" }, `训练 ${f.train.join(", ")} · 验收 ${f.acceptance.join(", ")}`)))));
    const changed = Object.entries(a.id_map_changed || {});
    nodes.push(el("details", {}, el("summary", {}, `逐 ID 映射：${Object.entries(a.id_map_summary || {}).map(([k, v]) => `${ACTION_TEXT[k] || k} ${v}`).join(" · ") || "—"}`),
      ...changed.map(([id, m]) => el("div", { class: "kv" }, el("span", { class: "mono" }, id), el("span", { class: "small mono" }, `${ACTION_TEXT[m.action] || m.action} · ${m.before} → ${m.after || "—"}`)))));
    const hashes = a.hashes || {};
    nodes.push(el("div", { class: "small muted mono" }, `源 sha256 ${hashes.source_sha256 || "—"}`), el("div", { class: "small muted mono" }, `新版本 sha256 ${hashes.target_sha256 || "（预览未写入）"}`));
    return el("div", {}, ...nodes);
  }

  async function openAudit(name) {
    let datasets;
    try { datasets = await api("/api/datasets"); } catch (e) { return toast(e.message, true); }
    const audited = datasets.filter((d) => d.audited);
    const value = name || audited.filter((d) => d.frozen).map((d) => d.name).pop() || audited.map((d) => d.name).pop();
    const body = el("div", {});
    let loadId = 0;
    const load = async () => {
      const id = ++loadId;
      body.replaceChildren(el("div", { class: "muted" }, "加载中…"));
      try {
        const audit = await api(`/api/datasets/${encodeURIComponent(pick.value)}/audit`);
        if (id === loadId) body.replaceChildren(auditView(audit));
      } catch (e) {
        if (id === loadId) body.replaceChildren(el("div", { class: "warn-text" }, e.message));
      }
    };
    const pick = dropdown({ label: "查看审计清单", value, onChange: load },
      datasets.map((d) => [d.name, `${d.name}${d.frozen ? " · 已冻结" : d.audited ? " · 未冻结" : " · 未审计"}`]));
    const source = el("input", { type: "text", value: datasets.find((d) => !d.audited)?.name || "cases_v2" });
    const target = el("input", { type: "text", placeholder: "新版本名，如 cases_v5" });
    const run = (dry) => async () => {
      if (!dry && !confirm(`生成新的不可变数据版本 ${target.value}？（原数据不会被修改）`)) return;
      try {
        const r = await api("/api/datasets/repair", { source: source.value.trim(), target: target.value.trim(), dry_run: dry });
        if (dry) body.replaceChildren(auditView(r));
        else { toast(`已生成 ${r.dataset}`); openAudit(r.dataset); }
      } catch (e) { toast(e.message, true); }
    };
    openModal("数据审计与修复（P0）", el("div", { class: "form" }, ...field("查看审计清单", pick)),
      el("details", {}, el("summary", {}, "从原始导入生成新的审计修复版本"),
        el("div", { class: "form" }, ...field("来源数据集", source), ...field("目标版本", target, "数据版本不可原地修改；缺图处理按逐 ID 审定表执行")),
        el("div", { class: "form-actions" }, el("button", { class: "btn", onclick: run(true) }, "修复预览"), el("button", { class: "btn primary", onclick: run(false) }, "生成并冻结"))),
      body);
    await load();
  }

  // ---------------------------------------------------------------- flow & status polling
  async function openFlow() {
    try { const f = await api("/api/flow"); openModal("Verifier ↔ Optimizer 闭环流程", renderFlow(f.mermaid)); } catch (e) { toast(e.message, true); }
  }

  async function refreshStatus() {
    clearTimeout(rsi.pollStatus);
    try {
      const s = await api("/api/status");
      if (s.extension) {
        const env = $("env");
        env.querySelectorAll(".rsi-chip").forEach((n) => n.remove());
        const add = (text, cls) => { const c = chip(text, cls); c.classList.add("rsi-chip"); env.append(c); };
        add(`批准版 ${s.pointers.approved}`, "pass");
        if (s.pointers.experimental) add(`实验版 ${s.pointers.experimental}`, "warn");
        add(s.optimizer_model ? "Optimizer tclaude(HY4) ✓" : "Optimizer 不可用（未找到 tclaude）", s.optimizer_model ? "pass" : "warn");
        if (s.optimizer_running) add(`优化中 ${s.optimizer_running}`, "warn");
        for (const c of s.pending_candidates) {
          if (!c.notified && !rsi.notified.has(c.candidate_id) && $("modal").classList.contains("hidden")) {
            rsi.notified.add(c.candidate_id);
            openDecision(c.candidate_id);
          }
        }
      }
    } catch (_) { /* offline: retry */ }
    rsi.pollStatus = setTimeout(refreshStatus, 8000);
  }

  for (const [id, fn] of [["btn-flow", openFlow], ["btn-conv", openConversations], ["btn-optimizer", openOptimizer],
    ["btn-versions", openVersions], ["btn-state", openState], ["btn-audit", () => openAudit()]]) {
    $(id)?.addEventListener("click", fn);
  }
  if (!LAN_VIEWER) refreshStatus();

  return { openSummary, openSupplement, sampleState, openDecision, renderFlow, openTask, openVersions };
})();
window.RSI = RSI;
