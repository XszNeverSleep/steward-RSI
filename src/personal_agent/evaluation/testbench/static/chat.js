"use strict";

(() => {
  const get = (id) => document.getElementById(id);
  const panel = get("chat-panel");
  const messages = get("chat-messages");
  const input = get("chat-input");
  const consent = get("chat-model-consent");
  const phone = get("chat-phone-consent");
  const valuesConsent = get("chat-values-consent");
  const profileConsent = get("chat-profile-consent");
  const metricChoices = get("chat-value-metrics");
  const selectedMetrics = () => Array.from(metricChoices.querySelectorAll("input:checked"), (item) => item.value);
  const demoMode = get("chat-demo-mode");
  const identityChoices = get("chat-identities");
  let identities = [];
  let identity = null;
  let demoAvailable = false;
  let demoOnly = false;
  let preview = null;
  let previewRequest = 0;
  let session = null;
  let busy = false;

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  function controls() {
    get("chat-send").disabled = busy || !identity || !consent.checked || (demoMode.checked && !profileConsent.checked);
    get("chat-clear").disabled = busy;
    get("chat-switch-identity").disabled = busy || !identity;
    demoMode.disabled = busy || !!session || !demoAvailable || demoOnly;
    identityChoices.disabled = busy || !!session;
    consent.disabled = busy;
    phone.disabled = busy || !!session || demoMode.checked;
    profileConsent.disabled = busy || !!session || !identity;
    valuesConsent.disabled = busy || !consent.checked || (!phone.checked && !demoMode.checked);
    metricChoices.disabled = busy || !!session || !valuesConsent.checked;
    for (const control of get("chat-pending").querySelectorAll("button, input, textarea")) control.disabled = busy;
    panel.setAttribute("aria-busy", String(busy));
  }

  function status(text, failed = false) {
    get("chat-state").textContent = text;
    get("chat-state").classList.toggle("failed", failed);
  }

  const labels = {
    height_cm: "身高（厘米）", weight_kg: "体重（公斤）", age: "年龄", sex: "生理性别",
    activity: "日常活动量", goal: "健康目标", pregnant: "是否处于孕期", allergies: "过敏情况",
    conditions: "已知疾病（自述）", medications: "用药记录", exercise_limits: "运动限制",
    limitations: "运动限制", venue: "运动场地", sessions_per_week: "每周运动次数",
    minutes_per_session: "每次运动分钟数", budget_yuan: "每日饮食预算（元）",
    symptoms: "症状", duration: "持续时间", severity: "严重程度", accompanying: "伴随症状",
    target_kcal: "每日目标热量（千卡）", consumed_kcal: "已摄入热量（千卡）",
    bmi: "BMI", bmr_kcal: "基础代谢（千卡/天）", tdee_kcal: "每日总消耗（千卡）",
    observations: "报告指标", patch: "要补充的档案信息", text: "报告文字", indicators: "报告指标",
    items: "食物与份量", requested_intake_kcal: "计划摄入热量（千卡）",
    goal_weight_loss_kg: "计划减重（公斤）", goal_weeks: "计划周期（周）", postoperative_days: "术后天数",
  };
  const metricNames = { steps: "步数", heartRate: "心率", restingHeartRate: "静息心率",
    heartRateVariability: "心率变异性", respiratoryRate: "呼吸频率", sleepAnalysis: "睡眠",
    activeEnergyBurned: "活动能量", weight: "体重", height: "身高", exerciseTime: "运动时间" };
  const choices = {
    sex: { male: "男", female: "女" }, activity: { sedentary: "久坐、很少运动", light: "轻度活动（每周1–3次）",
      moderate: "中度活动（每周3–5次）", active: "经常高强度活动", very_active: "体力劳动或大量训练" },
    goal: { fat_loss: "减脂", muscle_gain: "增肌", maintain: "维持健康" },
    venue: { home: "家中", gym: "健身房", outdoor: "户外" }, pregnant: { true: "是", false: "否" },
  };
  const fieldName = (key) => labels[key.split(".").pop()] || "补充信息";
  const timeText = (value) => new Date(value).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  const readable = (value, key = "") => {
    if (value === null || value === undefined) return "未提供";
    if (Array.isArray(value)) return value.length ? value.map((item) => readable(item, key)).join("；") : "无";
    if (typeof value === "object") return value.name ? `${value.name} ${value.value ?? value.result_text ?? ""} ${value.unit || ""}`.trim() : "请核对上方描述";
    if (typeof value === "boolean") return value ? "是" : "否";
    return choices[key]?.[value] || String(value);
  };

  function facts(result) {
    const list = node("dl", undefined, "chat-facts");
    const add = (name, value) => list.append(node("dt", name), node("dd", value));
    function collect(data) {
      if (data.identity_label) add("档案身份", data.identity_label);
      if (data.synthetic) add("数据来源", "合成演示数据 · 不来自真实用户或手机");
      for (const step of data.steps || []) collect(step.data || {});
      for (const [key, value] of Object.entries(data)) {
        if (["bmi", "bmr_kcal", "tdee_kcal", "target_kcal"].includes(key)) add(labels[key], readable(value));
      }
      for (const [key, value] of Object.entries(data.profile || {})) add(fieldName(key), readable(value, key));
      for (const [metric, info] of Object.entries(data.metrics || {})) {
        const name = metricNames[metric] || "健康指标";
        const stats = info.measurement_statistics;
        if (metric === "sleepAnalysis" && info.sleep_summary?.periods?.length) {
          for (const period of info.sleep_summary.periods.slice(-3)) {
            add("睡眠记录区间", `${timeText(period.first_asleep_start)} — ${timeText(period.last_asleep_end)}`);
            add("记录睡眠时长", `${Math.floor(period.asleep_minutes / 60)}小时${Math.round(period.asleep_minutes % 60)}分钟`);
          }
        } else if (stats) {
          const unit = { count: "步", kg: "公斤", min: "分钟", kcal: "千卡", "count/min": "次/分钟", bpm: "次/分钟" }[stats.unit] || stats.unit;
          const value = ["steps", "activeEnergyBurned", "exerciseTime"].includes(metric) ? stats.raw_sample_sum : stats.latest?.value ?? stats.mean;
          add(name, `${value} ${unit}`);
        } else add(name, info.measurement_note?.includes("卧床") ? "仅有卧床或清醒记录" : "暂无可用于回答的有效数值");
      }
    }
    collect(result.data || {});
    if (!list.children.length) add("处理结果", { success: "已完成本次分析", need_info: "需要补充或核对信息", fail: "本次未完成", safety_confirm: "请留意上方健康风险提示" }[result.status] || "请查看上方回复");
    return list;
  }

  function bubble(role, text, result) {
    const article = node("article", undefined, `chat-message ${role}`);
    article.append(node("span", role === "user" ? "你" : role === "error" ? "提示" : "健康顾问", "chat-message-label"));
    article.append(node("div", text, "chat-bubble"));
    if (result) {
      const detail = node("details");
      detail.append(node("summary", "查看数据依据与待办"), facts(result));
      article.append(detail);
    }
    messages.append(article);
    while (messages.children.length > 50) messages.firstElementChild.remove();
    messages.scrollTop = messages.scrollHeight;
  }

  function showPreview() {
    messages.querySelector(".chat-demo-preview")?.remove();
    if (!preview || !identity || !demoMode.checked) return;
    const detail = node("details", undefined, "chat-demo-preview");
    detail.open = true;
    detail.append(node("summary", `${identity.label} · 模拟健康数据与独立档案`), node("p", preview.note));
    detail.append(facts({ data: { profile: preview.profile, metrics: preview.health_data.metrics } }));
    detail.append(node("p", `生成于 ${timeText(preview.health_data.generated_at)} · 可查询近31天 · 档案版本 ${preview.profile_version}。设备记录为固定合成基线，修改档案不会改写历史模拟记录。`));
    messages.prepend(detail);
  }

  function invalidatePreview() {
    ++previewRequest;
    preview = null;
    showPreview();
  }

  async function refreshPreview() {
    invalidatePreview();
    const selected = identity;
    const requestId = previewRequest;
    if (!selected?.synthetic || !demoMode.checked) return true;
    try {
      const data = await request("/api/chat/demo-data", { identity_id: selected.id, demo_mode: true }, false);
      if (requestId !== previewRequest || identity?.id !== selected.id || !demoMode.checked) return false;
      if (data.identity_id !== selected.id || data.synthetic !== true) return false;
      preview = data;
      showPreview();
      return true;
    } catch (_) {
      return false;
    }
  }

  function updateIdentityStatus() {
    get("chat-current-identity").textContent = identity ? `${identity.label} · ${identity.synthetic ? "仅合成数据，与本人真实档案完全分离" : "仅本机本人真实记录，不生成缺测值"}` : "请先选择身份；切换身份将结束旧会话并清空待确认内容";
    get("chat-profile-consent-text").textContent = demoMode.checked ? "使用所选演示身份的独立加密档案；必要字段可发送给模型，修改经确认后保存" : "使用本人加密健康档案：必要字段可随问题发送给模型；修改经我确认后保存";
  }

  async function selectIdentity(item) {
    if (busy || session) return;
    identity = item;
    invalidatePreview();
    consent.checked = false;
    phone.checked = false;
    profileConsent.checked = false;
    valuesConsent.checked = false;
    input.value = "";
    pending({});
    updateIdentityStatus();
    welcome();
    controls();
    if (!item.synthetic) { status("已选择本人；请分别授权模型、真实数据和加密档案"); return; }
    status("正在准备此演示身份的模拟数据与独立档案…");
    const refreshing = refreshPreview();
    const requestId = previewRequest;
    const updated = await refreshing;
    if (requestId === previewRequest && identity?.id === item.id && !busy && !session) {
      status(updated ? "模拟数据已生成；勾选模型、独立档案及所需指标外发授权后开始体验" : "模拟档案预览暂不可用，请重选身份或检查加密配置", !updated);
    }
  }

  function renderIdentities() {
    identityChoices.replaceChildren(node("legend", "开始对话前，请先选择你的身份"));
    for (const item of identities.filter((item) => item.synthetic === demoMode.checked)) {
      const label = node("label", undefined, "chat-identity-card");
      const radio = node("input");
      radio.type = "radio";
      radio.name = "chat-identity";
      radio.value = item.id;
      radio.checked = identity?.id === item.id;
      radio.addEventListener("change", () => selectIdentity(item));
      const text = node("span");
      text.append(node("strong", item.label), node("small", item.description));
      label.append(radio, text);
      identityChoices.append(label);
    }
    updateIdentityStatus();
    controls();
  }

  async function loadIdentities() {
    try {
      const data = await request("/api/chat/identities", {}, false);
      identities = data.identities;
      demoAvailable = data.demo_available;
      demoOnly = data.demo_only;
      demoMode.checked = !!demoOnly;
      renderIdentities();
      status("请选择身份后再开始对话");
    } catch (error) {
      get("chat-current-identity").textContent = "身份目录不可用，请刷新页面或检查服务";
      status(error.message, true);
    }
  }

  function welcome() {
    messages.replaceChildren();
    bubble("assistant", "我是你的健康顾问。\n我可以陪你看懂睡眠和活动数据、解读报告指标，也能一起计算身体指标、安排饮食与运动，管理你的健康档案。\n今天想先了解哪一件事？");
    const starters = node("div", undefined, "chat-starters");
    for (const [title, description, question] of [
      ["睡眠与活动", "看看昨晚睡得怎样、今天活动了多少", "我昨晚睡眠如何，几点开始睡的？今天走了多少步？"],
      ["看懂报告", "粘贴指标、单位和参考范围，一起解读", "我想解读体检报告，需要提供哪些信息？"],
      ["身体指标", "计算BMI、基础代谢和每日热量", "帮我计算BMI和每日热量，需要哪些身体信息？"],
      ["饮食管理", "估算一餐热量，安排适合自己的饮食", "帮我估算午餐热量：一碗牛肉面和一个卤蛋"],
      ["运动计划", "结合时间、场地和身体限制制定计划", "帮我制定运动计划，需要哪些信息？"],
      ["我的健康档案", "查看、补充信息；核对后再保存", "查看我的健康档案"],
    ]) {
      const button = node("button");
      button.type = "button";
      button.append(node("strong", title), node("span", description));
      button.addEventListener("click", () => { input.value = question; input.focus(); });
      starters.append(button);
    }
    messages.append(starters, node("p", "身体不舒服时，也可以描述症状与持续时间，了解是否需要及时就医。这里提供健康参考，不替代医生诊断。", "chat-welcome-note"));
    showPreview();
  }

  async function request(path, body, useSession = true) {
    const headers = { "Content-Type": "application/json", "X-Testbench": "1" };
    if (useSession && session) headers["X-Chat-Session"] = session;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 95000);
    try {
      const response = await fetch(path, { method: "POST", headers, body: JSON.stringify(body), signal: controller.signal });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const error = new Error(data.error || `请求失败（HTTP ${response.status}）`);
        error.status = response.status;
        throw error;
      }
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  async function ensureSession(thinkingEnabled) {
    if (!session) {
      const data = await request("/api/chat/create", {
        allow_model_data: consent.checked, read_phone_cache: demoMode.checked ? false : phone.checked,
        identity_id: identity.id, demo_mode: demoMode.checked,
        thinking_enabled: thinkingEnabled,
        persistent_profile: profileConsent.checked,
        allow_health_values_to_model: valuesConsent.checked,
        health_value_metrics: valuesConsent.checked ? selectedMetrics() : [],
      }, false);
      session = data.session_id;
      get("chat-permissions").open = false;
      controls();
    }
  }

  function pending(data) {
    const box = get("chat-pending");
    if (activeDropdown && box.contains(activeDropdown.button)) closeDropdown();
    box.replaceChildren();
    box.classList.toggle("hidden", !data.pending || !data.pending_id);
    if (!data.pending || !data.pending_id) return;
    const pendingId = data.pending_id;
    const buttons = node("div", undefined, "chat-pending-actions");
    if (data.pending === "resume") {
      const fields = data.missing_fields || [];
      const complex = fields.some((key) => ["patch", "indicators", "items", "readings"].includes(key.split(".").pop()));
      if (complex) {
        box.append(node("p", "请直接在下方聊天框描述需要补充或更正的信息，无需填写技术格式。"));
        const describe = node("button", "继续描述", "btn primary");
        describe.type = "button";
        describe.addEventListener("click", () => input.focus());
        buttons.append(describe);
      } else {
        box.append(node("p", "补充你知道的信息即可，不确定的项目可以留空。"));
        const inputs = new Map();
        for (const key of fields) {
          const name = key.split(".").pop();
          const title = fieldName(key);
          if (choices[name]) {
            const control = dropdown({ label: title }, [["", "请选择"], ...Object.entries(choices[name])]);
            const field = node("div", title, "chat-field");
            field.append(control.button);
            box.append(field);
            inputs.set(key, control);
            continue;
          }
          const label = node("label", title, "chat-field");
          const control = node("input");
          control.type = ["height_cm", "weight_kg", "age", "sessions_per_week", "minutes_per_session", "budget_yuan", "target_kcal", "consumed_kcal", "requested_intake_kcal", "goal_weight_loss_kg", "goal_weeks", "postoperative_days"].includes(name) ? "number" : "text";
          if (control.type === "number") control.step = "any";
          else control.maxLength = 4000;
          if (["allergies", "conditions", "limitations", "exercise_limits", "medications"].includes(name)) control.placeholder = "多项用逗号分隔；确认没有时填“无”";
          control.setAttribute("aria-label", title);
          label.append(control);
          box.append(label);
          inputs.set(key, control);
        }
        const send = node("button", "继续分析", "btn primary");
        send.type = "button";
        send.addEventListener("click", () => {
          const answers = {};
          for (const [key, control] of inputs) {
            const text = control.value.trim();
            if (!text) continue;
            const name = key.split(".").pop();
            if (control.type === "number") answers[key] = Number(text);
            else if (name === "pregnant") answers[key] = text === "true";
            else if (["allergies", "conditions", "limitations", "exercise_limits", "medications"].includes(name)) answers[key] = text === "无" ? [] : text.split(/[,，、;；]/).map((item) => item.trim()).filter(Boolean);
            else answers[key] = text;
          }
          if (!Object.keys(answers).length) { status("请至少补充一项已知信息", true); return; }
          sendTurn("resume", "", answers, pendingId);
        });
        buttons.append(send);
      }
    } else {
      const payload = data.result?.data || {};
      const profile = payload.profile || payload.steps?.findLast((step) => step.data?.profile)?.data?.profile;
      const deleting = (data.missing_fields || []).includes("delete_consent");
      box.append(node("p", deleting ? "删除已保存的健康档案不可撤销。请核对范围后再确认。" : profile
        ? data.persistent_profile ? "这是一份尚未保存的草稿。请核对后确认，才会写入你的加密健康档案。" : "请核对草稿。当前使用临时档案，结束对话后不会保留。"
        : "请核对上方识别内容。确认后才会继续处理，不代表自动保存档案。"));
      box.prepend(node("p", `操作归属：${identity?.label || "当前身份"}${demoMode.checked ? "（模拟档案，与本人真实档案分离）" : ""}`));
      if (profile) box.append(facts({ data: { profile } }));
      const confirm = node("button", deleting ? "确认删除" : profile ? "确认保存" : "确认并继续", "btn primary");
      confirm.type = "button";
      confirm.addEventListener("click", () => sendTurn("confirm", "", {}, pendingId));
      buttons.append(confirm);
    }
    const cancel = node("button", "取消待办", "btn ghost");
    cancel.type = "button";
    cancel.addEventListener("click", () => sendTurn("reject", "", {}, pendingId));
    buttons.append(cancel);
    box.append(buttons);
  }

  async function sendTurn(action = "message", message = "", answers = {}, pendingId = null) {
    if (busy || !identity || !consent.checked || (demoMode.checked && !profileConsent.checked)) return;
    if (action === "message" && !message.trim()) return;
    if (action !== "message" && !pendingId) return;
    const thinkingEnabled = state.thinkingEnabled;
    pending({});
    if (action === "confirm") invalidatePreview();
    busy = true;
    controls();
    status(thinkingEnabled ? "正在思考并处理，请稍候…" : "正在处理（思考已关闭），请稍候…");
    try {
      await ensureSession(thinkingEnabled);
      if (action === "message") {
        for (const item of messages.querySelectorAll(".chat-starters, .chat-welcome-note")) item.remove();
        bubble("user", message);
        input.value = "";
      }
      else if (action === "resume") bubble("user", Object.entries(answers).map(([key, value]) => `${fieldName(key)}：${readable(value, key.split(".").pop())}`).join("\n"));
      else bubble("user", action === "confirm" ? "确认执行当前待办" : "取消当前待办");
      const data = await request("/api/chat/message", {
        action, message, answers, allow_model_data: consent.checked,
        allow_health_values_to_model: valuesConsent.checked,
        thinking_enabled: thinkingEnabled,
        pending_id: pendingId,
      });
      bubble("assistant", data.reply, data.result);
      pending(data);
      const refreshed = !demoMode.checked || !(action === "confirm" || data.result?.data?.saved || data.result?.data?.deleted) || await refreshPreview();
      const shared = data.result?.data?.phone_values_reply_completed;
      status(!refreshed ? "本轮已返回，档案预览暂未刷新；旧预览已移除，请重选身份查看" : data.pending ? "请补充/确认，或直接输入新问题" : shared
        ? "已更新，可以继续问我"
        : data.result?.data?.phone_values_reply_error ? "本轮模型回复未完成，可以稍后重试" : "可以继续提问");
    } catch (error) {
      const text = error.name === "AbortError" ? "请求超时。请等待上一轮完成后再试。" : error.message;
      pending({});
      bubble("error", text);
      if (action === "confirm" && demoMode.checked) await refreshPreview();
      status(text, true);
      if (error.status === 404) session = null;
    } finally {
      busy = false;
      controls();
      input.focus();
    }
  }

  async function clear() {
    if (busy) return;
    busy = true;
    controls();
    try {
      if (session) {
        try { await request("/api/chat/clear", {}); }
        catch (error) { if (error.status !== 404) throw error; }
      }
      session = null;
      pending({});
      input.value = "";
      invalidatePreview();
      welcome();
      const refreshed = await refreshPreview();
      status(refreshed ? "会话已清空，档案预览已更新；各身份已保存档案仍保留" : "会话已清空，档案预览暂不可用；旧预览已移除，请重选身份查看");
      return true;
    } catch (error) { status(error.message, true); return false; }
    finally { busy = false; controls(); }
  }

  function setPanelOpen(open) {
    if (!open && activeDropdown && panel.contains(activeDropdown.button)) closeDropdown();
    panel.classList.toggle("hidden", !open);
    get("btn-chat").setAttribute("aria-expanded", String(open));
    (open ? input : get("btn-chat")).focus();
  }

  get("btn-chat").addEventListener("click", () => setPanelOpen(panel.classList.contains("hidden")));
  get("chat-close").addEventListener("click", () => setPanelOpen(false));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !panel.classList.contains("hidden") &&
        get("modal").classList.contains("hidden") && get("drawer").classList.contains("hidden")) {
      setPanelOpen(false);
    }
  });
  get("chat-clear").addEventListener("click", clear);
  async function resetIdentity() {
    if (!await clear()) return;
    identity = null;
    preview = null;
    consent.checked = false;
    phone.checked = false;
    profileConsent.checked = false;
    valuesConsent.checked = false;
    renderIdentities();
    welcome();
    status("请重新选择身份；旧会话和待确认内容已清空，档案未删除");
  }
  get("chat-switch-identity").addEventListener("click", resetIdentity);
  demoMode.addEventListener("change", resetIdentity);
  profileConsent.addEventListener("change", controls);
  consent.addEventListener("change", async () => {
    if (!consent.checked) { valuesConsent.checked = false; await clear(); }
    controls();
    status(consent.checked ? "输入健康问题，按 Enter 发送" : "授权已关闭，未发送新请求");
  });
  phone.addEventListener("change", () => {
    if (!phone.checked) valuesConsent.checked = false;
    controls();
  });
  valuesConsent.addEventListener("change", async () => {
    if (session) await clear();
    controls();
    status(valuesConsent.checked ? "已选择发送健康数值；发送下一条问题时生效" : "健康数值授权已关闭；先前已发送的数据无法撤回");
  });
  get("chat-metrics-all").addEventListener("click", () => {
    for (const item of metricChoices.querySelectorAll("input")) item.checked = true;
  });
  get("chat-metrics-none").addEventListener("click", () => {
    for (const item of metricChoices.querySelectorAll("input")) item.checked = false;
  });
  get("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    sendTurn("message", input.value.trim());
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      sendTurn("message", input.value.trim());
    }
  });
  welcome();
  controls();
  loadIdentities();
})();
