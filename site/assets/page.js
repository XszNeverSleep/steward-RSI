(function () {
  "use strict";

  /* ===== 入口地址：同一域名下按路径区分 ===== */
  var BASE = window.location.origin;
  var ENTRY = { console: BASE + "/console/", testbench: BASE + "/testbench/" };

  var D = window.STEWARD_DATA || {};
  var NS = "http://www.w3.org/2000/svg";

  function el(tag, attrs, text) {
    var n = document.createElement(tag);
    for (var k in attrs || {}) n.setAttribute(k, attrs[k]);
    if (text != null) n.textContent = text;
    return n;
  }
  function sv(tag, attrs, text) {
    var n = document.createElementNS(NS, tag);
    for (var k in attrs || {}) n.setAttribute(k, attrs[k]);
    if (text != null) n.textContent = text;
    return n;
  }
  function fmt(n) { return n == null ? "—" : Number(n).toLocaleString("zh-CN"); }

  document.querySelectorAll("[data-entry]").forEach(function (a) { a.href = ENTRY[a.getAttribute("data-entry")]; });
  document.querySelectorAll("[data-entry-text]").forEach(function (s) { s.textContent = ENTRY[s.getAttribute("data-entry-text")]; });
  document.querySelectorAll("[data-host]").forEach(function (s) { s.textContent = window.location.host; });

  /* ---------- hero stats：数字滚动 ---------- */
  var h = D.hero || {};
  var stats = [
    [h.cases_total, "条评测用例"],
    [h.cases_test, "条独立验收集，不参与训练"],
    [h.abilities, "个能力编号（F / H / C / K…）"],
    [h.runs, "次测试台评测运行"],
    [h.tests, "个自动化测试（pytest）"]
  ];
  var st = document.getElementById("stats");
  stats.forEach(function (s) {
    var d = el("div", { "class": "stat" });
    var b = el("b", null, fmt(s[0]));
    d.appendChild(b);
    d.appendChild(el("span", null, s[1]));
    st.appendChild(d);
    if (s[0] == null) return;
    var target = Number(s[0]), t0 = null;
    function tick(ts) {
      if (t0 === null) t0 = ts;
      var p = Math.min(1, (ts - t0) / 900);
      var eased = 1 - Math.pow(1 - p, 3);
      b.textContent = fmt(Math.round(target * eased));
      if (p < 1) requestAnimationFrame(tick);
    }
    requestAnimationFrame(tick);
  });

  /* ---------- 气泡轮换 ---------- */
  var say = document.getElementById("say");
  if (say) {
    var lines = ["早，今天先算哪笔账？", "这句我听懂了，拆成两步。", "缺一个数，问你一句就好。",
      "房贷提前还？两种都算给你看。", "体检单那三个箭头，逐项讲。", "记好了，下次不用再说一遍。"];
    var li = 0;
    setInterval(function () {
      li = (li + 1) % lines.length;
      say.classList.add("fade");
      setTimeout(function () { say.textContent = lines[li]; say.classList.remove("fade"); }, 380);
    }, 4200);
  }

  /* ---------- 滚动入场 ---------- */
  var revs = document.querySelectorAll("[data-rev]");
  if ("IntersectionObserver" in window) {
    var ro = new IntersectionObserver(function (es) {
      es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add("in"); ro.unobserve(e.target); } });
    }, { rootMargin: "0px 0px -12% 0px", threshold: 0.12 });
    revs.forEach(function (n) { ro.observe(n); });
  } else {
    revs.forEach(function (n) { n.classList.add("in"); });
  }

  /* ---------- lightbox ---------- */
  var lb = document.getElementById("lb");
  var lbImg = lb.querySelector("img"), lbCap = lb.querySelector("p");
  document.querySelectorAll("[data-lb]").forEach(function (f) {
    f.setAttribute("tabindex", "0");
    f.setAttribute("role", "button");
    function open() {
      lbImg.src = f.getAttribute("data-lb");
      lbImg.alt = f.getAttribute("data-cap") || "";
      lbCap.textContent = f.getAttribute("data-cap") || "";
      if (lb.showModal) lb.showModal(); else window.open(lbImg.src, "_blank", "noopener");
    }
    f.addEventListener("click", open);
    f.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); }
    });
  });
  lb.addEventListener("click", function (e) { if (e.target === lb || e.target.id === "lbClose") lb.close(); });

  /* ---------- hover 提示 ---------- */
  var tip = document.getElementById("tip");
  function bindTip(node) {
    node.addEventListener("mousemove", function (e) {
      var parts = (node.getAttribute("data-tip") || "").split("|");
      tip.textContent = "";
      tip.appendChild(document.createTextNode(parts[0]));
      if (parts[1]) { tip.appendChild(el("br")); tip.appendChild(el("code", null, parts[1])); }
      tip.style.opacity = 1;
      tip.style.left = Math.min(e.clientX + 14, window.innerWidth - 330) + "px";
      tip.style.top = (e.clientY + 16) + "px";
    });
    node.addEventListener("mouseleave", function () { tip.style.opacity = 0; });
  }

  function chip(parent, x, y, w, hgt, cls, title, sub, tipText) {
    var g = sv("g", { "class": "hot", "data-tip": tipText });
    g.appendChild(sv("rect", { x: x, y: y, width: w, height: hgt, rx: 9, "class": "d-box " + cls }));
    g.appendChild(sv("text", { x: x + w / 2, y: y + (sub ? hgt / 2 - 2 : hgt / 2 + 5), "text-anchor": "middle", "class": "d-s" }, title));
    if (sub) g.appendChild(sv("text", { x: x + w / 2, y: y + hgt / 2 + 14, "text-anchor": "middle", "class": "d-xs" }, sub));
    parent.appendChild(g);
    return g;
  }

  var fin = document.getElementById("finChips");
  [["账本", "记账/收支", "记账与收支统计|agents/financial/ledger/"],
   ["诊断", "财务体检", "财务健康诊断：结余率、负债、应急金|agents/financial/diagnosis/"],
   ["预算", "预算编排", "按收入与目标编排月度预算|agents/financial/budget/"],
   ["规划", "储蓄/贷款", "储蓄、房贷、提前还款、教育金逐月测算|agents/financial/planning/"],
   ["配置", "风险测评", "风险测评与资产配置比例|agents/financial/allocation/"],
   ["反诈", "话术识别", "诈骗话术识别与风险拦截|agents/financial/fraud/"],
   ["行情", "估值/技术面", "指数、黄金、汇率、个股的行情估值与技术面|agents/financial/market/"]].forEach(function (f, i) {
    var col = i % 4, row = Math.floor(i / 4);
    chip(fin, 26 + col * 88, 378 + row * 52, 80, 44, "chip-fin", f[0], f[1], f[2]);
  });
  chip(fin, 26 + 3 * 88, 430, 80, 44, "chip-run", "编排", "LangGraph", "Plan & Execute + ReAct 主干编排|agents/financial/orchestrator/");

  var hea = document.getElementById("heaChips");
  [["档案", "确认保存", "health.manage_profile：草稿、确认保存、查看、删除|agents/health/capabilities/"],
   ["指标", "BMI/TDEE", "health.calculate_body_metrics|agents/health/capabilities/"],
   ["报告", "可读图", "health.analyze_report|agents/health/capabilities/"],
   ["分诊", "科室/紧急度", "health.triage_symptoms|agents/health/capabilities/"],
   ["饮食", "记录/建议", "health.manage_diet|agents/health/capabilities/"],
   ["运动", "计划", "health.generate_exercise_plan|agents/health/capabilities/"],
   ["手机", "HealthKit", "health.query_phone_data：加密 HealthKit 缓存|agents/health/phone_data.py"],
   ["组合能力", "", "报告+档案、饮食+运动、打卡+预算、档案摘要|agents/health/capabilities/"]].forEach(function (f, i) {
    var col = i % 4, row = Math.floor(i / 4);
    chip(hea, 426 + col * 88, 378 + row * 52, 80, 44, "chip-hea", f[0], f[1], f[2]);
  });

  var rt = document.getElementById("rtChips");
  [["角色路由模型", "steward / sub_agent", "RoleRoutedClient：按角色选择 HY4 / HY4-flash|runtime/models/routing.py"],
   ["预算", "BudgetTracker", "统一的调用次数与 Token 预算|runtime/policies/"],
   ["Tracing", "事件树 · PII 打码", "EventTracer + JsonlSink，写盘前打码|runtime/tracing/"],
   ["加密存储", "AES-GCM SQLite", "EncryptedJsonStore：按 owner + kind 存加密记录|runtime/storage/encrypted.py"],
   ["媒体 / 工具", "图片 · 工具注册", "图片输入与工具调用|runtime/media/ · runtime/tools/"],
   ["contracts", "共享协议", "跨层共享的数据结构，最底层，不依赖任何上层|src/personal_agent/contracts/"]].forEach(function (f, i) {
    chip(rt, 24 + i * 127, 562, 118, 52, "chip-run", f[0], f[1], f[2]);
  });

  var rsi = document.getElementById("rsiChips");
  [["真实对话", "用户授权采集", "控制台底部开关控制是否采集本次对话|evaluation/testbench/"],
   ["评测运行", "训练 / 验收集", "按能力、类型批量跑用例，多维判分|evaluation/"],
   ["Verifier", "HY4 判分 + 归因", "规则 + 裁判模型判分，并归因到 Agent / 能力|verification/"],
   ["人工审定", "必须人工", "逐维度改判，写下迭代目标|evaluation/testbench/"],
   ["Optimizer", "tclaude / HY4", "在隔离 worktree 中改代码|optimization/optimizer.py"],
   ["Gate", "测试 + 重放", "diff 合规、受保护文件、自动测试、对话重放、无退化|optimization/guards.py"],
   ["版本中心", "实验 / 正式 / 回滚", "人工决定上线方式，可随时回滚|optimization/rsi_loop.py"]].forEach(function (f, i, arr) {
    var y = 140 + i * 68;
    chip(rsi, 836, y, 138, 52, i === 3 || i === 6 ? "chip-rsi" : "chip-run", f[0], f[1], f[2]);
    if (i < arr.length - 1) {
      rsi.appendChild(sv("path", { d: "M905 " + (y + 52) + "V" + (y + 66), "class": "d-line", "marker-end": "url(#ar)" }));
    }
  });

  /* ---------- 一轮对话流程图 ---------- */
  (function () {
    var s = document.getElementById("flowSvg");
    var defs = sv("defs");
    var mk = sv("marker", { id: "ar2", viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto" });
    mk.appendChild(sv("path", { d: "M0 0L10 5L0 10z", fill: "var(--fg3)" }));
    defs.appendChild(mk);
    s.appendChild(defs);
    var steps = [
      ["① 载入上下文", "会话历史 + 记忆", "按开关决定是否读取已保存档案与记忆|agents/steward/memory.py"],
      ["② 意图路由", "一次结构化调用", "输出意图类型与 1–3 个步骤|agents/steward/agent.py"],
      ["③ 拆分步骤", "1–3 步 · 依赖", "after / pass_from 一层依赖|agents/steward/agent.py"],
      ["④ 调用子 Agent", "多域并行", "通过 AgentRegistry 调金融 / 健康|agents/steward/adapters.py"],
      ["⑤ 追问或汇总", "答题卡 / 分段回答", "needs_input 合并为答题卡；否则按域汇总、安全闸|agents/steward/agent.py"],
      ["⑥ 写记忆", "只记稳定事实", "推导值、症状、行情不入记忆|agents/steward/memory.py"]
    ];
    var w = 144, gap = 20, x0 = 22, y0 = 24, hh = 70;
    steps.forEach(function (st2, i) {
      var x = x0 + i * (w + gap);
      var g = chip(s, x, y0, w, hh, i === 1 ? "chip-ste" : (i === 3 ? "chip-fin" : "chip-run"), st2[0], st2[1], st2[2]);
      bindTip(g);
      if (i < steps.length - 1) {
        s.appendChild(sv("path", { d: "M" + (x + w) + " " + (y0 + hh / 2) + "H" + (x + w + gap - 2), "class": "d-line", "marker-end": "url(#ar2)" }));
      }
    });
    var routeX = x0 + (w + gap) + w / 2;
    s.appendChild(sv("text", { x: routeX, y: 128, "text-anchor": "middle", "class": "d-xs" }, "6 类意图"));
    var intents = [
      ["task", "任务", "进入 ③ → ⑥ 全流程", "chip-ste"],
      ["chitchat", "闲聊", "steward-agent 直接回答", "chip-run"],
      ["out_of_scope", "越界", "固定拒答（法律 / 诊断用药 / 编程）", "chip-run"],
      ["memory", "记忆", "查看 / 删除记忆", "chip-run"],
      ["answer", "答题", "补全答题卡，续跑上一轮", "chip-hea"],
      ["cancel", "取消", "放弃当前追问", "chip-run"]
    ];
    var iw = 152, ig = 12, ix0 = (1000 - (intents.length * iw + (intents.length - 1) * ig)) / 2;
    s.appendChild(sv("path", { d: "M" + routeX + " " + (y0 + hh) + "V138", "class": "d-line" }));
    s.appendChild(sv("path", { d: "M" + (ix0 + iw / 2) + " 150H" + (ix0 + 5 * (iw + ig) + iw / 2), "class": "d-line" }));
    s.appendChild(sv("path", { d: "M" + routeX + " 138V150", "class": "d-line" }));
    intents.forEach(function (it, i) {
      var x = ix0 + i * (iw + ig);
      s.appendChild(sv("path", { d: "M" + (x + iw / 2) + " 150V172", "class": "d-line", "marker-end": "url(#ar2)" }));
      var g = sv("g", { "class": "hot", "data-tip": it[1] + "：" + it[2] + "|intent = " + it[0] });
      g.appendChild(sv("rect", { x: x, y: 176, width: iw, height: 64, rx: 10, "class": "d-box " + it[3] }));
      g.appendChild(sv("text", { x: x + iw / 2, y: 200, "text-anchor": "middle", "class": "d-t" }, it[1]));
      g.appendChild(sv("text", { x: x + iw / 2, y: 222, "text-anchor": "middle", "class": "d-xs", style: "font-family:var(--mono)" }, it[0]));
      s.appendChild(g);
      bindTip(g);
    });
    s.appendChild(sv("text", { x: 500, y: 280, "text-anchor": "middle", "class": "d-s" }, "只有 task 会调用子 Agent；answer 把答题卡结果交回上一轮挂起的步骤继续执行。"));
    s.appendChild(sv("text", { x: 500, y: 304, "text-anchor": "middle", "class": "d-xs" }, "每一步都写入 EventTracer：路由结果、子 Agent、耗时、模型调用次数，在 Console「本轮回执」中可见。"));
  })();

  /* ---------- RSI 闭环 ---------- */
  (function () {
    var s = document.getElementById("rsiSvg");
    var defs = sv("defs");
    var mk = sv("marker", { id: "ar3", viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto" });
    mk.appendChild(sv("path", { d: "M0 0L10 5L0 10z", fill: "var(--rsi)" }));
    defs.appendChild(mk);
    s.appendChild(defs);
    var nodes = [
      ["真实对话", "控制台采集（可关闭）", false, "用户同意后采集；按人、按会话分组"],
      ["Verifier 判分", "规则 + HY4 裁判 · 归因", false, "多维判分：硬性、内容、禁止项；归因到 Agent / 能力"],
      ["人工审定", "改判 · 写迭代目标", true, "人工逐维度确认，写下可验收的迭代目标"],
      ["Verifier 总结", "原因 · 修复方向 · 验收条件", false, "生成交给 Optimizer 的任务说明"],
      ["Optimizer", "tclaude / HY4 · 隔离 worktree", false, "在独立工作区改代码，产出候选 v0…vN"],
      ["Gate", "自动测试 · 对话重放 · 无退化", false, "审定对话在新旧版本各重放一遍，原本通过的不能变差"],
      ["版本决策", "实验更新 / 正式发布 / 回滚", true, "人工决定上线方式；不满足正式门禁只能实验更新"]
    ];
    var cx = 500, cy = 232, rx = 360, ry = 172, n = nodes.length, bw = 196, bh = 62;
    s.appendChild(sv("ellipse", { cx: cx, cy: cy, rx: rx, ry: ry, fill: "none", stroke: "var(--rsi)", "stroke-opacity": 0.28, "stroke-width": 2, "stroke-dasharray": "6 6", "class": "d-dash" }));
    var pts = nodes.map(function (_, i) {
      var a = -Math.PI / 2 + i * 2 * Math.PI / n;
      return [cx + rx * Math.cos(a), cy + ry * Math.sin(a)];
    });
    pts.forEach(function (p, i) {
      var q = pts[(i + 1) % n];
      var dx = q[0] - p[0], dy = q[1] - p[1], L = Math.sqrt(dx * dx + dy * dy);
      var ux = dx / L, uy = dy / L;
      var pad = function (vx, vy) {
        var tx = Math.abs(vx) > 1e-6 ? (bw / 2 + 6) / Math.abs(vx) : 1e9;
        var ty = Math.abs(vy) > 1e-6 ? (bh / 2 + 6) / Math.abs(vy) : 1e9;
        return Math.min(tx, ty);
      };
      var d = pad(ux, uy);
      if (L > 2 * d + 10) {
        s.appendChild(sv("path", { d: "M" + (p[0] + ux * d) + " " + (p[1] + uy * d) + "L" + (q[0] - ux * d) + " " + (q[1] - uy * d), stroke: "var(--rsi)", "stroke-width": 1.8, fill: "none", "marker-end": "url(#ar3)" }));
      }
    });
    nodes.forEach(function (nd, i) {
      var p = pts[i];
      var g = sv("g", { "class": "hot", "data-tip": nd[3] });
      g.appendChild(sv("rect", { x: p[0] - bw / 2, y: p[1] - bh / 2, width: bw, height: bh, rx: 12, "class": "d-box " + (nd[2] ? "chip-rsi" : ""), "stroke-width": nd[2] ? 2 : 1.2 }));
      g.appendChild(sv("text", { x: p[0], y: p[1] - 4, "text-anchor": "middle", "class": "d-t" }, nd[0]));
      g.appendChild(sv("text", { x: p[0], y: p[1] + 16, "text-anchor": "middle", "class": "d-xs" }, nd[1]));
      s.appendChild(g);
      bindTip(g);
    });
    s.appendChild(sv("text", { x: cx, y: cy - 8, "text-anchor": "middle", "class": "d-t", style: "font-size:20px" }, "RSI"));
    s.appendChild(sv("text", { x: cx, y: cy + 16, "text-anchor": "middle", "class": "d-s" }, "人在回路中的自我改进"));
    s.appendChild(sv("text", { x: cx, y: cy + 36, "text-anchor": "middle", "class": "d-xs" }, "紫色描边 = 必须人工确认"));
  })();

  document.querySelectorAll("#arch .hot").forEach(bindTip);

  /* ---------- 图表 ---------- */
  function lineChart(box, data, color) {
    if (!data || !data.length) { box.appendChild(el("p", { "class": "muted" }, "暂无数据")); return; }
    var W = 560, H = 260, L = 40, R = 16, T = 22, B = 34;
    var s = sv("svg", { viewBox: "0 0 " + W + " " + H, role: "img" });
    var iw = W - L - R, ih = H - T - B;
    [0, 25, 50, 75, 100].forEach(function (v) {
      var y = T + ih - v / 100 * ih;
      s.appendChild(sv("line", { x1: L, x2: W - R, y1: y, y2: y, "class": "grid" }));
      s.appendChild(sv("text", { x: L - 8, y: y + 4, "text-anchor": "end", "class": "lab" }, v + "%"));
    });
    var step = data.length > 1 ? iw / (data.length - 1) : 0;
    var pts = data.map(function (d, i) { return [L + i * step, T + ih - d.rate / 100 * ih]; });
    var area = "M" + pts[0][0] + " " + (T + ih) + pts.map(function (p) { return "L" + p[0] + " " + p[1]; }).join("") + "L" + pts[pts.length - 1][0] + " " + (T + ih) + "Z";
    s.appendChild(sv("path", { d: area, fill: color, "fill-opacity": 0.08 }));
    s.appendChild(sv("path", { d: "M" + pts.map(function (p) { return p[0] + " " + p[1]; }).join("L"), fill: "none", stroke: color, "stroke-width": 2.5, "stroke-linejoin": "round" }));
    data.forEach(function (d, i) {
      var p = pts[i], last = i === data.length - 1;
      var g = sv("g", { "class": "pt" });
      g.appendChild(sv("title", null, d.label + "：" + d.rate + "%（" + d.n + " 例）"));
      g.appendChild(sv("circle", { cx: p[0], cy: p[1], r: last ? 6 : 4.5, fill: last ? color : "var(--ink2)", stroke: color, "stroke-width": 2 }));
      g.appendChild(sv("text", { x: p[0], y: p[1] - 11, "text-anchor": "middle", "class": "val" }, d.rate + "%"));
      g.appendChild(sv("text", { x: p[0], y: H - 12, "text-anchor": "middle", "class": "lab" }, d.x));
      s.appendChild(g);
    });
    box.appendChild(s);
  }
  function barChart(box, data, color, nKey, nSuffix) {
    if (!data || !data.length) { box.appendChild(el("p", { "class": "muted" }, "暂无数据")); return; }
    var W = 560, row = 34, LW = 168, RW = 78, H = data.length * row + 10;
    var s = sv("svg", { viewBox: "0 0 " + W + " " + H, role: "img" });
    var bw = W - LW - RW;
    [0, 50, 100].forEach(function (v) {
      var x = LW + v / 100 * bw;
      s.appendChild(sv("line", { x1: x, x2: x, y1: 0, y2: H - 6, "class": "grid" }));
    });
    data.forEach(function (d, i) {
      var y = i * row + 6;
      var c = typeof color === "function" ? color(d) : color;
      s.appendChild(sv("text", { x: LW - 10, y: y + 17, "text-anchor": "end", "class": "lab" }, d.name));
      s.appendChild(sv("rect", { x: LW, y: y + 4, width: bw, height: 18, rx: 5, fill: "rgba(36,31,27,.07)" }));
      var g = sv("g");
      g.appendChild(sv("title", null, d.name + "：" + d.rate + "%（" + d[nKey] + nSuffix + "）"));
      g.appendChild(sv("rect", { x: LW, y: y + 4, width: Math.max(2, d.rate / 100 * bw), height: 18, rx: 5, fill: c }));
      s.appendChild(g);
      s.appendChild(sv("text", { x: LW + Math.max(2, d.rate / 100 * bw) + 6, y: y + 17, "class": "val" }, d.rate + "%"));
      s.appendChild(sv("text", { x: W - 4, y: y + 17, "text-anchor": "end", "class": "lab" }, fmt(d[nKey]) + nSuffix));
    });
    box.appendChild(s);
  }
  function cv(name) { return "var(" + name + ")"; }
  lineChart(document.getElementById("chH2"), D.h2, cv("--hea"));
  lineChart(document.getElementById("chMedia"), D.media, cv("--gold"));
  barChart(document.getElementById("chScale"), D.scale, function (d) {
    return d.rate >= 60 ? cv("--jade") : d.rate >= 30 ? cv("--gold") : cv("--rsi");
  }, "n", " 例");
  barChart(document.getElementById("chDomain"), D.domains, function (d) {
    return d.name.indexOf("金融") === 0 ? cv("--fin") : d.name.indexOf("健康") === 0 ? cv("--hea") : cv("--rsi");
  }, "total", " 例");

  var f = D.final_h2 || {};
  var h2s = D.h2 || [];
  var k = [
    [(f.rate != null ? f.rate + "%" : "—"), "H2 final 通过率（" + fmt(f.pass) + " / " + fmt(f.total) + "）", true],
    [(h2s.length ? "+" + Math.round(h2s[h2s.length - 1].rate - h2s[0].rate) + " pt" : "—"), "H2 从 v0 到 final 的提升", true],
    [(f.p50_s != null ? f.p50_s + " s" : "—"), "H2 final 单轮耗时中位数", false],
    [fmt(h.runs), "次评测运行（含 Optimizer 回归）", false]
  ];
  var kb = document.getElementById("kpis");
  k.forEach(function (x) {
    var d = el("div", { "class": "kpi" + (x[2] ? " good" : "") });
    d.appendChild(el("b", null, x[0]));
    d.appendChild(el("span", null, x[1]));
    kb.appendChild(d);
  });

  var cav = document.getElementById("caveat");
  cav.appendChild(el("b", null, "怎么读这些数字　"));
  cav.appendChild(document.createTextNode("数据快照 " + (D.snapshot || "—") + "，来自测试台训练集运行。通过率是裁判模型按多维度严格判分的结果（任一硬性检查不过即判失败），不等于线上用户满意度。单项能力经过几轮 RSI 迭代可以从 0% 提升到 90% 以上，但端到端全量训练集目前仍偏低——这正是 RSI 闭环接下来要逐个能力解决的问题。"));
  document.getElementById("snap").textContent = "评测数据快照：" + (D.snapshot || "—");

  /* ---------- 演示视频与章节 ---------- */
  (function () {
    var video = document.getElementById("video");
    var vbox = document.getElementById("vbox");
    var list = document.getElementById("chapters");
    var totalEl = document.getElementById("chap-total");
    var nowEl = document.getElementById("chap-now");
    var barEl = document.getElementById("chap-progress");
    var countEl = document.getElementById("chap-count");
    var dataEl = document.getElementById("tour-data");
    if (!video || !vbox || !list || !dataEl) return;

    var data = {};
    try { data = JSON.parse(dataEl.textContent || "{}") || {}; } catch (err) { data = {}; }
    var chapters = data.chapters || [];

    var btns = [], starts = [], lastOn = -1, built = false;

    function mmss(t) {
      t = Math.max(0, Math.round(t));
      var m = Math.floor(t / 60), sec = t % 60;
      return (m < 10 ? "0" : "") + m + ":" + (sec < 10 ? "0" : "") + sec;
    }

    function mark(idx) {
      if (idx === lastOn) return;
      if (btns[lastOn]) btns[lastOn].classList.remove("on");
      lastOn = idx;
      var b = btns[idx];
      if (!b) return;
      b.classList.add("on");
      var top = b.offsetTop, h = b.offsetHeight;
      if (top < list.scrollTop || top + h > list.scrollTop + list.clientHeight) {
        list.scrollTo({ top: Math.max(0, top - list.clientHeight / 2 + h / 2), behavior: "smooth" });
      }
    }

    function update() {
      if (!starts.length) return;
      var t = video.currentTime || 0, idx = 0;
      for (var i = 0; i < starts.length; i++) if (t + 0.4 >= starts[i]) idx = i;
      mark(idx);
      if (nowEl) nowEl.textContent = mmss(t);
      if (barEl) {
        var span = video.duration || (starts[starts.length - 1] + 30) || 1;
        barEl.style.width = Math.min(100, (t / span) * 100) + "%";
      }
    }

    function build() {
      if (built || !chapters.length) return;
      built = true;
      chapters.forEach(function (c) {
        var b = el("button", { "class": "chap", type: "button", "title": "跳到 " + mmss(c.start) + " · " + c.title });
        b.appendChild(el("img", { src: c.thumb, alt: "", loading: "lazy" }));
        var m = el("div");
        m.appendChild(el("div", { "class": "t" }, mmss(c.start)));
        m.appendChild(el("div", { "class": "n" }, c.title));
        if (c.sub) m.appendChild(el("div", { "class": "g" }, c.sub));
        b.appendChild(m);
        b.addEventListener("click", function () {
          if (video.readyState >= 1) video.currentTime = Math.min(c.start + 0.05, Math.max(video.duration - 0.2, 0));
          var pr = video.play();
          if (pr && pr.catch) pr.catch(function () {});
          if (window.innerWidth < 1020) video.scrollIntoView({ behavior: "smooth", block: "center" });
        });
        list.appendChild(b);
        btns.push(b);
        starts.push(c.start);
      });
      if (countEl) countEl.textContent = chapters.length;
      if (totalEl) totalEl.textContent = data.total || mmss(video.duration || 0);
      update();
    }

    video.addEventListener("loadedmetadata", function () { build(); update(); });
    video.addEventListener("timeupdate", update);
    video.addEventListener("seeked", update);
    video.addEventListener("error", function () { vbox.classList.add("no-media"); });
    build();
  })();

  /* ---------- 菜单高亮 ---------- */
  var links = Array.prototype.slice.call(document.querySelectorAll("#menu a"));
  if ("IntersectionObserver" in window) {
    var io = new IntersectionObserver(function (es) {
      es.forEach(function (e) {
        if (e.isIntersecting) {
          links.forEach(function (a) { a.classList.toggle("on", a.getAttribute("href") === "#" + e.target.id); });
        }
      });
    }, { rootMargin: "-45% 0px -50% 0px" });
    links.forEach(function (a) {
      var t = document.querySelector(a.getAttribute("href"));
      if (t) io.observe(t);
    });
  }
})();
