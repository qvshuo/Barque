const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const page = document.body.dataset.page;
const form = $("#management, #settings-form");
const reauth = $("#reauth");
const reauthOpen = $("#reauth-open");
const reauthForm = $("#reauth-form");
let noticeTimer;

class ApiError extends Error {
  constructor(message, status = 0, code = "network_error") {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function feedback(message, error = false) {
  const box = $("#feedback");
  box.textContent = message;
  box.toggleAttribute("data-error", error);
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {
    box.textContent = "";
  }, 6000);
}

let authState = page === "login" ? "unauthenticated" : "authenticated";
function setAuth(next, error = "") {
  authState = next;
  document.body.dataset.authState = next;
  reauthOpen.hidden = next !== "deferred";
  const submitting = next === "submitting";
  const open = next === "prompting" || submitting;
  if (open && !reauth.open) reauth.showModal();
  if (!open && reauth.open) reauth.close();
  const btn = $("[type=submit]", reauth);
  btn.disabled = submitting;
  btn.textContent = submitting ? "登录中…" : "登录";
  const errorBox = $(".error", reauthForm);
  errorBox.textContent = error;
  errorBox.hidden = !error;
}

const requireLogin = () => (authState === "authenticated" || authState === "deferred") && setAuth("prompting");

async function api(path, method = "GET", data = {}) {
  let response;
  try {
    response = await fetch(`/api${path}`, {
      method,
      signal: AbortSignal.timeout(30000),
      headers: method === "GET" ? {} : { "Content-Type": "application/json", "X-Barque-Request": "1" },
      body: method === "GET" ? undefined : JSON.stringify(data),
    });
  } catch (error) {
    const timedOut = error.name === "TimeoutError";
    throw new ApiError(
      timedOut ? "请求超时，请刷新页面确认后重试" : "网络连接失败，请检查连接后重试",
      0,
      timedOut ? "timeout" : "network_error",
    );
  }
  if (response.status === 401 && !path.startsWith("/auth/")) {
    requireLogin();
    throw new ApiError("请重新登录后保存", 401, "unauthorized");
  }
  if (!response.ok) {
    const value = await response.json().catch(() => null);
    throw new ApiError(value?.error || `请求失败 (${response.status})`, response.status, value?.code);
  }
  return response.status === 204 ? undefined : response.json();
}

function confirmAction(title, description, accept = "放弃更改", cancel = "继续编辑") {
  const dialog = $("#confirm");
  if (dialog.open) return Promise.resolve(false);
  $("#confirm-title").textContent = title;
  $("#confirm-description").textContent = description;
  const ok = $("#confirm-ok");
  const no = $("#confirm-cancel");
  ok.textContent = accept;
  no.textContent = cancel;
  dialog.returnValue = "";
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => {
      ok.onclick = no.onclick = null;
      resolve(dialog.returnValue === "ok");
    }, { once: true });
    ok.onclick = () => dialog.close("ok");
    no.onclick = () => dialog.close("cancel");
    dialog.showModal();
    no.focus();
  });
}

const fieldEntries = (root) => $$("input[name],select[name]", root).filter((el) => el.name !== "notify_enabled");

function groups() {
  return $$("#groups > .editor-group").map((group) => {
    const name = $("[name=category]", group).value;
    return {
      name,
      subscriptions: $$(".editor", group).map((row) => {
        const values = Object.fromEntries(fieldEntries(row).map((el) => [el.name, el.value]));
        return {
          ...values,
          id: row.dataset.id,
          category: name,
          billing_interval: Number(values.billing_interval),
          amount: Number(values.amount),
          notify_enabled: $("[name=notify_enabled]", row).checked,
        };
      }),
    };
  });
}

function settings() {
  const value = Object.fromEntries(fieldEntries(form).map((el) => [el.name, el.value]));
  value.remind_before_days = Number(value.remind_before_days);
  return value;
}

function snapshot() {
  if (!form) return "";
  if (page !== "subscriptions") return JSON.stringify(settings());
  const out = [];
  for (const group of $$("#groups > .editor-group")) {
    out.push($("[name=category]", group).value);
    for (const row of $$(".editor", group)) {
      out.push(row.dataset.id);
      for (const el of $$("input[name],select[name]", row))
        out.push(el.type === "checkbox" ? el.checked : el.value);
    }
    out.push("\0");
  }
  return JSON.stringify(out);
}

function labelEntry(entry) {
  const isGroup = entry.classList.contains("editor-group");
  const value = $(isGroup ? "[name=category]" : "[name=name]", entry).value || (isGroup ? "新分类" : "新订阅");
  entry.setAttribute("aria-label", value);
  for (const [action, label] of [["up", "上移"], ["down", "下移"], ["delete", "删除"]])
    $(`.order [data-action=${action}]`, entry).setAttribute("aria-label", `${value}${isGroup ? " 分类" : ""} ${label}`);
}

const labels = (root = null) => (root ? labelEntry(root) : $$("#groups > .editor-group, .editor").forEach(labelEntry));

let saved = snapshot();
let formState = "clean";
let formDirty = false;
let formError = "";
let formErrorIsAuth = false;
let beforeLeave = "clean";
const isFormBusy = () => formState === "submitting" || formState === "testing" || formState === "importing";
const computeDirty = () => (formDirty = form ? snapshot() !== saved : false);
const guardUnload = () => Boolean(form && formState !== "leaving" && (isFormBusy() || computeDirty()));

function setForm(next, { error = "", isAuth = false, entry = null, skipLabels = false } = {}) {
  formState = next;
  formError = error;
  formErrorIsAuth = isAuth;
  if (!form) return;
  const busy = isFormBusy();
  const changed = formDirty;
  form.dataset.formState = formState;
  form.setAttribute("aria-busy", String(busy));
  if (page === "subscriptions" && !skipLabels) labels(entry);
  $("fieldset", form).disabled = busy;
  const errorBox = $(".error", form);
  errorBox.textContent = formError;
  errorBox.hidden = !formError;
  $(".reload", form).hidden = formState !== "conflict";
  $(".savebar", form).style.visibility = changed || formState === "conflict" || (formState === "error" && Boolean(formError)) ? "visible" : "hidden";
  $(".dirty", form).hidden = !changed;
  const saveBtn = $(".save", form);
  saveBtn.disabled = busy || !changed;
  saveBtn.textContent = formState === "submitting" ? "保存中…" : "保存";
  if (page === "settings") {
    const importBtn = $("#import");
    const exportBtn = $("#export");
    importBtn.disabled = exportBtn.disabled = busy || changed;
    importBtn.title = exportBtn.title = changed ? "请先保存或放弃当前未保存的更改" : "";
    const testBtn = $("#test-notification");
    testBtn.disabled = busy || !form.elements.notify_url.value.trim();
    testBtn.textContent = formState === "testing" ? "发送中…" : "测试通知";
  }
}

function onFormEdit(opts = {}) {
  if (!form || isFormBusy()) return;
  const dirty = computeDirty();
  if (formState === "conflict" && dirty) return setForm("conflict", { error: formError, ...opts });
  setForm(dirty ? "dirty" : "clean", opts);
}

async function leave(action) {
  if (isFormBusy()) return false;
  if (computeDirty() && !(await confirmAction("放弃未保存的更改？", "离开后，这些更改将不会保存。"))) return false;
  if (form) {
    beforeLeave = formState;
    formState = "leaving";
  }
  try {
    await action();
    return true;
  } catch (error) {
    if (form) {
      const dirty = computeDirty();
      const restored = (beforeLeave === "conflict" || beforeLeave === "error") && dirty ? beforeLeave : dirty ? "dirty" : "clean";
      const keepErr = restored === "conflict" || restored === "error";
      setForm(restored, { error: keepErr ? formError : "", isAuth: keepErr ? formErrorIsAuth : false, skipLabels: true });
    }
    throw error;
  }
}

$("#confirm").addEventListener("keydown", (event) => {
  if (event.key !== "Tab") return;
  const first = $("#confirm-cancel");
  const last = $("#confirm-ok");
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});
window.addEventListener("beforeunload", (event) => {
  if (guardUnload()) {
    event.preventDefault();
    event.returnValue = "";
  }
});
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href]");
  if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
  if (guardUnload() && link.origin === location.origin) {
    event.preventDefault();
    void leave(() => location.assign(link.href));
  }
});
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  if (!computeDirty()) location.reload();
  else setForm(formState, { error: formError, isAuth: formErrorIsAuth });
});

let loggingOut = false;
const logoutButton = $("#logout");
logoutButton?.addEventListener("click", async () => {
  if (loggingOut) return;
  try {
    await leave(async () => {
      loggingOut = true;
      logoutButton.disabled = true;
      logoutButton.setAttribute("aria-busy", "true");
      try {
        await api("/auth/logout", "POST");
      } finally {
        loggingOut = false;
        logoutButton.disabled = false;
        logoutButton.setAttribute("aria-busy", "false");
      }
      location.reload();
    });
  } catch (error) {
    feedback(error.message, true);
  }
});

const loginForm = $("#login-form");
if (loginForm) {
  let loginState = "idle";
  const setLogin = (next, error = "") => {
    loginState = next;
    const submitting = next === "submitting";
    loginForm.dataset.formState = next;
    loginForm.setAttribute("aria-busy", String(submitting));
    $("button", loginForm).disabled = submitting;
    $("button", loginForm).textContent = submitting ? "登录中…" : "登录";
    $(".error", loginForm).textContent = error;
    $(".error", loginForm).hidden = !error;
  };
  loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (loginState === "submitting") return;
    setLogin("submitting");
    try {
      await api("/auth/login", "POST", { password: loginForm.elements.password.value });
      setLogin("idle");
      location.reload();
    } catch (error) {
      setLogin("idle", error.message);
    }
  });
}

reauthOpen.addEventListener("click", () => authState === "deferred" && setAuth("prompting"));
$("#reauth-cancel").addEventListener("click", () => authState === "prompting" && setAuth("deferred"));
reauthForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (authState !== "prompting") return;
  setAuth("submitting");
  try {
    await api("/auth/login", "POST", { password: reauthForm.elements.password.value });
    setAuth("authenticated");
    reauthForm.reset();
    window.dispatchEvent(new Event("barque:authenticated"));
  } catch (error) {
    setAuth("prompting", error.message);
  }
});
reauth.addEventListener("close", () => {
  reauthForm.reset();
  if (authState === "prompting") setAuth("deferred");
});

if (form) {
  window.addEventListener("barque:authenticated", () => {
    if (formState === "error" && formErrorIsAuth)
      setForm(computeDirty() ? "dirty" : "clean", { skipLabels: true });
  });
  const handleEdit = (event) => {
    if (event.target.name === "currency") event.target.value = event.target.value.toUpperCase();
    const skipLabels = page === "subscriptions" && event.target.name !== "name" && event.target.name !== "category";
    onFormEdit({ entry: event.target.closest(".editor, .editor-group"), skipLabels });
  };
  form.addEventListener("input", handleEdit);
  form.addEventListener("change", handleEdit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (isFormBusy() || !computeDirty()) return;
    const button = $(".save", form);
    const focused = document.activeElement;
    setForm("submitting", { skipLabels: true });
    const payload = page === "subscriptions" ? { categories: groups(), revision: form.dataset.revision } : settings();
    try {
      const result = await api(page === "subscriptions" ? "/subscription-groups" : "/settings", "PUT", payload);
      if (page === "subscriptions") applyGroups(result);
      else applySettings(result);
      saved = snapshot();
      formDirty = false;
      setForm("clean", { skipLabels: page !== "subscriptions" });
      feedback("已保存");
    } catch (error) {
      const conflict = page === "subscriptions" && (error.status === 409 || error.code === "revision_conflict");
      setForm(conflict ? "conflict" : "error", {
        error: error.message,
        isAuth: !conflict && (error.status === 401 || error.code === "unauthorized"),
        skipLabels: true,
      });
    } finally {
      if (form.contains(focused) && (document.activeElement === document.body || document.activeElement === button) && !$("dialog[open]")) {
        const target = focused.matches(":enabled") && getComputedStyle(focused).visibility !== "hidden" ? focused : $("fieldset input, [data-action=add-group]", form);
        target?.focus({ preventScroll: target === focused });
      }
    }
  });
  $(".reload", form).addEventListener("click", () => void leave(() => location.reload()));
  setForm("clean");
}

function orderActions() {
  for (const container of $$("#groups, .editors")) {
    [...container.children].forEach((entry, index, entries) => {
      const actions = $(".order", entry);
      if (!actions) return;
      $("[data-action=up]", actions).disabled = index === 0;
      $("[data-action=down]", actions).disabled = index === entries.length - 1;
    });
  }
}

function applyGroups(result) {
  form.dataset.revision = result.revision;
  $$("#groups > .editor-group").forEach((group, i) => {
    const value = result.categories[i];
    $("[name=category]", group).value = value.name;
    $$(".editor", group).forEach((row, j) => {
      const item = value.subscriptions[j];
      row.dataset.id = item.id;
      for (const input of $$("[name]", row)) {
        if (input.type === "checkbox") input.checked = item[input.name];
        else input.value = item[input.name];
      }
    });
  });
  orderActions();
}

if (page === "subscriptions") {
  orderActions();
  const names = new Intl.DisplayNames(["zh-CN"], { type: "currency" });
  for (const option of $$("#currencies option"))
    option.textContent = names.of(option.value) || option.textContent;
  form.addEventListener("click", (event) => {
    const button = event.target.closest("[data-action]");
    if (!button || isFormBusy()) return;
    const action = button.dataset.action;
    let focusTarget;
    let addedRoot = null;
    if (action === "add-group" || action === "add-subscription") {
      const fragment = $(action === "add-group" ? "#group-template" : "#subscription-template").content.cloneNode(true);
      addedRoot = fragment.firstElementChild;
      if (action === "add-subscription") {
        addedRoot.dataset.id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
        const today = new Date();
        $("[name=payment_date]", addedRoot).value = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
      }
      (action === "add-group" ? $("#groups") : $(".editors", button.closest(".editor-group"))).append(fragment);
      $("input", addedRoot).focus();
    } else {
      const entry = button.closest(".editor, .editor-group");
      if (action === "delete") {
        const sibling = entry.nextElementSibling || entry.previousElementSibling;
        focusTarget = (sibling && $("input", sibling)) || (entry.classList.contains("editor") ? $("[data-action=add-subscription]", entry.closest(".editor-group")) : $("[data-action=add-group]", form));
        entry.remove();
      }
      if (action === "up" && entry.previousElementSibling) entry.previousElementSibling.before(entry);
      if (action === "down" && entry.nextElementSibling) entry.nextElementSibling.after(entry);
      if (action === "up" || action === "down") focusTarget = button;
    }
    orderActions();
    onFormEdit({ entry: addedRoot, skipLabels: !addedRoot });
    if (focusTarget) {
      if (focusTarget.disabled) focusTarget = $("input", focusTarget.closest(".editor, .editor-group"));
      focusTarget.focus();
    }
  });
}

function applySettings(result) {
  for (const [key, value] of Object.entries(result))
    if (form.elements[key]) form.elements[key].value = value;
}

if (page === "settings") {
  $("#test-notification").addEventListener("click", async () => {
    if (isFormBusy()) return;
    setForm("testing");
    try {
      await api("/test-notification", "POST", { notify_url: form.elements.notify_url.value });
      feedback("已发送");
    } catch (error) {
      feedback(error.message, true);
    } finally {
      setForm(computeDirty() ? "dirty" : "clean");
    }
  });
  $("#export").addEventListener("click", async () => {
    try {
      const data = await api("/configuration");
      const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = "barque-config.json";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      feedback(error.message, true);
    }
  });
  const input = $("#import-file");
  $("#import").addEventListener("click", () => input.click());
  input.addEventListener("change", async () => {
    const file = input.files[0];
    input.value = "";
    if (!file || isFormBusy()) return;
    let value;
    try {
      if (file.size > 2 * 1024 * 1024) throw new Error();
      value = JSON.parse(await file.text());
      if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
    } catch {
      feedback("无法读取配置文件，请选择有效的 JSON 文件（不超过 2 MB）", true);
      return;
    }
    if (!(await confirmAction("导入并覆盖配置？", "当前应用设置和订阅将被文件中的配置覆盖。此操作无法撤销。", "确认导入", "取消"))) return;
    setForm("importing");
    try {
      applySettings(await api("/configuration", "PUT", value));
      saved = snapshot();
      formDirty = false;
      setForm("clean");
      feedback("配置已导入并生效");
    } catch (error) {
      setForm(computeDirty() ? "dirty" : "clean");
      feedback(error.message, true);
    }
  });
}

if (page === "home") {
  const moneyFormatters = new Map();
  const moneyFmt = (currency = "CNY", compact = false) => {
    const key = `${currency}:${compact ? 1 : 0}`;
    if (!moneyFormatters.has(key))
      moneyFormatters.set(key, new Intl.NumberFormat("zh-CN", { style: "currency", currency, notation: compact ? "compact" : "standard" }));
    return moneyFormatters.get(key);
  };
  const formatMoney = () => {
    for (const el of $$("[data-money]")) {
      const value = Number(el.dataset.money);
      el.textContent = moneyFmt(el.dataset.currency || "CNY", el.hasAttribute("data-compact") && Math.abs(value) >= 1000000).format(value);
    }
  };
  const times = () => {
    for (const el of $$("time")) {
      const value = new Date(el.textContent);
      if (!Number.isNaN(value.valueOf())) el.textContent = value.toLocaleString("zh-CN");
    }
  };
  const controlKey = (el) => `${el.dataset.id}:${el.dataset.payment}:${el.dataset.renewal}`;

  let dashState = "idle";
  let syncState = "fresh";
  let activeKey = null;
  let lastMarkup = null;
  let lastEtag = null;
  const initialEtag = $("#dashboard")?.dataset.etag || null;
  let refreshing = null;
  let timer;

  function renderDashboard() {
    const root = $("#dashboard");
    if (!root) return;
    const toggling = dashState === "toggling";
    root.dataset.dashboardState = dashState;
    root.dataset.syncState = syncState;
    root.setAttribute("aria-busy", String(dashState !== "idle"));
    $$(".renew", root).forEach((control) => {
      control.disabled = toggling;
      if (toggling && activeKey && controlKey(control) === activeKey) control.setAttribute("aria-busy", "true");
      else control.removeAttribute("aria-busy");
    });
  }

  function patchRenewalCard(button, result) {
    const card = button.closest("article.subscription");
    const progress = card && $("progress", card);
    if (card) card.dataset.cycleState = result.cycle_state;
    if (progress) {
      progress.className = result.cycle_state;
      const pct = result.visual_progress_percent ?? progress.value;
      progress.value = pct;
      progress.setAttribute("aria-valuetext", `${result.progress_valuetext}；账期进度 ${pct}%`);
    }
    const name = (card && $("h3", card)?.textContent) || "";
    button.setAttribute("aria-pressed", result.renewed ? "true" : "false");
    button.setAttribute("aria-label", `${name}：${result.action_aria_label}`);
    button.title = result.action_title;
    button.textContent = result.action_label;
    if (!result.summary) return;
    const expEl = $('.summary [data-summary-key="expiring_subscription_count"]');
    if (expEl) {
      expEl.textContent = String(result.summary.expiring_subscription_count);
      expEl.dataset.nonzero = String(result.summary.expiring_subscription_count > 0);
    }
    const dueEl = $('.summary [data-summary-key="monthly_due_cny"]');
    if (dueEl) {
      const due = Number(result.summary.monthly_due_cny);
      dueEl.dataset.money = String(due);
      const formatted = result.monthly_due_cny_formatted || `¥${due.toFixed(2)}`;
      dueEl.title = formatted;
      dueEl.setAttribute("aria-label", formatted);
      dueEl.textContent = moneyFmt("CNY", dueEl.hasAttribute("data-compact") && Math.abs(due) >= 1000000).format(due);
    }
  }

  async function refresh() {
    if (refreshing) return refreshing;
    if (dashState === "idle") {
      dashState = "refreshing";
      renderDashboard();
    }
    refreshing = (async () => {
      try {
        const headers = { "X-Barque-Fragment": "dashboard" };
        if (lastEtag) headers["If-None-Match"] = lastEtag;
        const response = await fetch("/", { headers, signal: AbortSignal.timeout(30000) });
        if (response.status === 304) {
          syncState = "fresh";
          return;
        }
        if (response.status === 401) {
          requireLogin();
          throw new ApiError("请重新登录", 401, "unauthorized");
        }
        if (!response.ok) throw new Error("无法加载订阅，请刷新后重试");
        const etag = response.headers.get("ETag");
        if (etag) lastEtag = etag;
        const markup = await response.text();
        if (markup !== lastMarkup) {
          const next = new DOMParser().parseFromString(markup, "text/html").querySelector("#dashboard");
          if (!next) {
            requireLogin();
            throw new ApiError("请重新登录", 401, "unauthorized");
          }
          const scroll = window.scrollY;
          const focused = document.activeElement?.closest(".renew")?.dataset;
          $("#dashboard").replaceWith(next);
          renderDashboard();
          times();
          formatMoney();
          if (focused) {
            $$(".renew").find((c) => c.dataset.id === focused.id && c.dataset.payment === focused.payment && c.dataset.renewal === focused.renewal)?.focus({ preventScroll: true });
          }
          window.scrollTo({ top: scroll, behavior: "instant" });
          lastMarkup = markup;
        }
        syncState = "fresh";
      } catch (error) {
        syncState = "stale";
        throw error;
      } finally {
        refreshing = null;
        if (dashState === "refreshing") dashState = "idle";
        renderDashboard();
      }
    })();
    return refreshing;
  }

  times();
  formatMoney();
  renderDashboard();

  document.addEventListener("click", async (event) => {
    const button = event.target.closest(".renew");
    if (!button || dashState === "toggling") return;
    const orig = { id: button.dataset.id, payment: button.dataset.payment, renewal: button.dataset.renewal, pressed: button.getAttribute("aria-pressed") };
    activeKey = controlKey(button);
    dashState = "toggling";
    renderDashboard();
    let completed = false;
    try {
      if (refreshing) await refreshing.catch(() => {});
      const current = $$(".renew").find((c) => c.dataset.id === orig.id);
      if (!current || current.dataset.payment !== orig.payment || current.dataset.renewal !== orig.renewal || current.getAttribute("aria-pressed") !== orig.pressed) {
        throw new Error("订阅状态已更新，请重新操作");
      }
      const baselineEtag = lastEtag || $("#dashboard")?.dataset.etag || initialEtag;
      const result = await api("/renewal-status", "PUT", {
        subscription_id: current.dataset.id,
        payment_date: current.dataset.payment,
        renewal_date: current.dataset.renewal,
        renewed: current.getAttribute("aria-pressed") !== "true",
      });
      patchRenewalCard(current, result);
      const concurrentChange = Boolean(
        result.dashboard_etag && baselineEtag && result.previous_etag !== baselineEtag
      );
      lastMarkup = null;
      if (concurrentChange) {
        lastEtag = null;
        await refresh().catch(() => {});
      } else {
        lastEtag = result.dashboard_etag || null;
        const root = $("#dashboard");
        if (root && result.dashboard_etag) root.dataset.etag = result.dashboard_etag;
      }
      completed = true;
    } catch (error) {
      feedback(error.message, true);
    } finally {
      const doneKey = activeKey;
      dashState = "idle";
      activeKey = null;
      renderDashboard();
      if (completed) $$(".renew").find((c) => controlKey(c) === doneKey)?.focus({ preventScroll: true });
    }
  });

  const schedule = () => {
    if (document.hidden || dashState === "toggling") return;
    clearTimeout(timer);
    timer = setTimeout(() => refresh().catch(() => {}), 100);
  };
  window.addEventListener("barque:authenticated", schedule);
  setInterval(schedule, 60000);
  window.addEventListener("focus", schedule);
  document.addEventListener("visibilitychange", schedule);
}
