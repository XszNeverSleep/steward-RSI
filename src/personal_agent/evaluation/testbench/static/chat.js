"use strict";

(() => {
  const get = (id) => document.getElementById(id);
  const panel = get("chat-panel");
  const messages = get("chat-messages");
  const input = get("chat-input");
  const consent = get("chat-model-consent");
  const phone = get("chat-phone-consent");
  let session = null;
  let busy = false;

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  function controls() {
    get("chat-send").disabled = busy || !consent.checked;
    get("chat-clear").disabled = busy;
    consent.disabled = busy;
    phone.disabled = busy || !!session;
    for (const button of get("chat-pending").querySelectorAll("button")) button.disabled = busy;
    panel.setAttribute("aria-busy", String(busy));
  }

  function status(text, failed = false) {
    get("chat-state").textContent = text;
    get("chat-state").classList.toggle("failed", failed);
  }

  function bubble(role, text, result) {
    const article = node("article", undefined, `chat-message ${role}`);
    article.append(node("span", role === "user" ? "你" : role === "error" ? "提示" : "健康 Agent", "chat-message-label"));
    article.append(node("div", text, "chat-bubble"));
    if (result) {
      const detail = node("details");
      detail.append(node("summary", "查看工具结果摘要"), node("pre", JSON.stringify(result, null, 2)));
      article.append(detail);
    }
    messages.append(article);
    while (messages.children.length > 50) messages.firstElementChild.remove();
    messages.scrollTop = messages.scrollHeight;
  }

  function welcome() {
    messages.replaceChildren();
    bubble("assistant", "你好，我是健康 Agent。可以计算身体指标、解读文字报告，或查询 USB 自动同步的本地缓存。这里的档案仅在当前会话有效。查询手机数据前，请额外勾选缓存读取授权。");
    const starters = node("div", undefined, "chat-starters");
    for (const question of ["身高175厘米、体重70公斤，帮我算BMI", "查询今天步数，告诉我数据是否完整、是否过期"]) {
      const button = node("button", question, "btn ghost");
      button.type = "button";
      button.addEventListener("click", () => { input.value = question; input.focus(); });
      starters.append(button);
    }
    messages.append(starters);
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

  async function ensureSession() {
    if (!session) {
      const data = await request("/api/chat/create", {
        allow_model_data: consent.checked, read_phone_cache: phone.checked,
      }, false);
      session = data.session_id;
    }
  }

  function pending(data) {
    const box = get("chat-pending");
    box.replaceChildren();
    box.classList.toggle("hidden", !data.pending);
    if (!data.pending) return;
    const buttons = node("div", undefined, "chat-pending-actions");
    if (data.pending === "resume") {
      box.append(node("p", `请补充：${(data.missing_fields || []).join("、")}。填写 JSON，不要猜测未知信息。`));
      const answers = node("textarea");
      answers.rows = 3;
      answers.maxLength = 8000;
      answers.setAttribute("aria-label", "补充字段JSON");
      answers.value = JSON.stringify(Object.fromEntries((data.missing_fields || []).map((key) => [key, null])), null, 2);
      box.append(answers);
      const send = node("button", "提交补充", "btn primary");
      send.type = "button";
      send.addEventListener("click", () => {
        try {
          const value = JSON.parse(answers.value);
          if (!value || Array.isArray(value) || typeof value !== "object") throw new Error("请填写 JSON 对象");
          sendTurn("resume", "", value);
        } catch (error) { status(error.message, true); }
      });
      buttons.append(send);
    } else {
      box.append(node("p", "请先核对上方工具结果。确认仅执行当前待办；档案变更只影响临时会话，不写真实档案。"));
      const confirm = node("button", "确认执行", "btn primary");
      confirm.type = "button";
      confirm.addEventListener("click", () => sendTurn("confirm"));
      buttons.append(confirm);
    }
    const cancel = node("button", "取消待办", "btn ghost");
    cancel.type = "button";
    cancel.addEventListener("click", () => sendTurn("reject"));
    buttons.append(cancel);
    box.append(buttons);
  }

  async function sendTurn(action = "message", message = "", answers = {}) {
    if (busy || !consent.checked) return;
    if (action === "message" && !message.trim()) return;
    busy = true;
    controls();
    status("正在处理，请稍候…");
    try {
      await ensureSession();
      if (action === "message") { bubble("user", message); input.value = ""; }
      else if (action === "resume") bubble("user", JSON.stringify(answers, null, 2));
      else bubble("user", action === "confirm" ? "确认执行当前待办" : "取消当前待办");
      const data = await request("/api/chat/message", { action, message, answers, allow_model_data: consent.checked });
      bubble("assistant", data.reply, data.result);
      pending(data);
      status(data.pending ? "请补充/确认，或直接输入新问题" : "可以继续提问；会话上下文仅保存在内存中");
    } catch (error) {
      const text = error.name === "AbortError" ? "请求超时。请等待上一轮完成后再试。" : error.message;
      bubble("error", text);
      status(text, true);
      if (error.status === 404) { session = null; pending({}); }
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
      if (session) await request("/api/chat/clear", {});
      session = null;
      pending({});
      welcome();
      status("会话已结束并清空；可以开始新对话");
    } catch (error) { status(error.message, true); }
    finally { busy = false; controls(); }
  }

  get("btn-chat").addEventListener("click", () => {
    panel.classList.remove("hidden");
    get("btn-chat").setAttribute("aria-expanded", "true");
    input.focus();
  });
  get("chat-close").addEventListener("click", () => {
    panel.classList.add("hidden");
    get("btn-chat").setAttribute("aria-expanded", "false");
    get("btn-chat").focus();
  });
  get("chat-clear").addEventListener("click", clear);
  consent.addEventListener("change", async () => {
    if (!consent.checked) await clear();
    controls();
    status(consent.checked ? "输入健康问题，按 Enter 发送" : "授权已关闭，未发送新请求");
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
})();
