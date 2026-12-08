"use strict";

const form = document.getElementById("viewer-login");
const statusText = document.getElementById("login-status");
const submit = form.querySelector("button");

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = true;
  statusText.textContent = "正在登录…";
  try {
    const reply = await fetch("/api/account/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: document.getElementById("username").value.trim(),
        password: document.getElementById("password").value,
      }),
    });
    const result = await reply.json();
    if (!reply.ok) throw new Error(result.error || "登录未完成，请重试。");
    location.reload();
  } catch (error) {
    statusText.textContent = error.message;
    submit.disabled = false;
  }
});
submit.disabled = false;
