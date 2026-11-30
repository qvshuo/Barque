const page = document.body.dataset.page;
const form = document.querySelector("#management, #settings-form");
let noticeTimer;

class ApiError extends Error {
  constructor(message, status = 0, code = "network_error") {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

/**
 * Minimal zero-dependency finite state machine helper.
 * Each transition may specify a target string or reducer function `(ctx, payload, state) => nextState`.
 */
function createMachine({ initial, context = {}, transitions = {}, onTransition }) {
  let state = initial;
  const ctx = { ...context };
  const machine = {
    get state() {
      return state;
    },
    get context() {
      return ctx;
    },
    send(event, payload) {
      const handler = transitions[state]?.[event];
      if (!handler) return false;
      const prev = state;
      const next = typeof handler === "function" ? handler(ctx, payload, prev) : handler;
      if (!next) return false;
      state = next;
      onTransition?.(state, ctx, prev, event, payload);
      return true;
    },
  };
  return machine;
}

function feedback(message, error = false) {
  const box = document.querySelector("#feedback");
  box.textContent = message;
  box.toggleAttribute("data-error", error);
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {
    box.textContent = "";
  }, 6000);
}

const reauth = document.querySelector("#reauth");
const reauthOpen = document.querySelector("#reauth-open");
const reauthForm = document.querySelector("#reauth-form");
const reauthCancel = document.querySelector("#reauth-cancel");

function renderReauth(state, ctx) {
  document.body.dataset.authState = state;
  reauthOpen.hidden = state !== "deferred";
  const submitting = state === "submitting";
  const shouldOpen = state === "prompting" || submitting;
  if (shouldOpen && !reauth.open) reauth.showModal();
  if (!shouldOpen && reauth.open) reauth.close();
  const submitBtn = reauthForm.querySelector("[type=submit]");
  submitBtn.disabled = submitting;
  submitBtn.textContent = submitting ? "登录中…" : "登录";
  const errorBox = reauthForm.querySelector(".error");
  errorBox.textContent = ctx.error;
  errorBox.hidden = !ctx.error;
}

const reauthMachine = createMachine({
  initial: page === "login" ? "unauthenticated" : "authenticated",
  context: { error: "" },
  transitions: {
    authenticated: {
      EXPIRE: (ctx) => {
        ctx.error = "";
        return "prompting";
      },
    },
    deferred: {
      EXPIRE: (ctx) => {
        ctx.error = "";
        return "prompting";
      },
      OPEN: (ctx) => {
        ctx.error = "";
        return "prompting";
      },
    },
    prompting: {
      DISMISS: (ctx) => {
        ctx.error = "";
        return "deferred";
      },
      SUBMIT: (ctx) => {
        ctx.error = "";
        return "submitting";
      },
    },
    submitting: {
      SUCCESS: (ctx) => {
        ctx.error = "";
        return "authenticated";
      },
      FAIL: (ctx, payload) => {
        ctx.error = payload.message;
        return "prompting";
      },
    },
  },
  onTransition(state, ctx, _prev, event) {
    renderReauth(state, ctx);
    if (event === "SUCCESS") {
      reauthForm.reset();
      window.dispatchEvent(new Event("barque:authenticated"));
    }
  },
});

function requireLogin() {
  reauthMachine.send("EXPIRE");
}

async function api(path, method = "GET", data = {}) {
  let response;
  try {
    response = await fetch(`/api${path}`, {
      method,
      signal: AbortSignal.timeout(30000),
      headers:
        method === "GET"
          ? {}
          : {
              "Content-Type": "application/json",
              "X-Barque-Request": "1",
            },
      body: method === "GET" ? undefined : JSON.stringify(data),
    });
  } catch (error) {
    throw new ApiError(
      error.name === "TimeoutError"
        ? "请求超时，请刷新页面确认后重试"
        : "网络连接失败，请检查连接后重试",
      0,
      error.name === "TimeoutError" ? "timeout" : "network_error",
    );
  }
  if (response.status === 401 && !path.startsWith("/auth/")) {
    requireLogin();
    throw new ApiError("请重新登录后保存", 401, "unauthorized");
  }
  if (!response.ok) {
    const value = await response.json().catch(() => null);
    throw new ApiError(
      value?.error || `请求失败 (${response.status})`,
      response.status,
      value?.code || `http_${response.status}`,
    );
  }
  return response.status === 204 ? undefined : response.json();
}

function confirmAction(title, description, accept = "放弃更改", cancel = "继续编辑") {
  const dialog = document.querySelector("#confirm");
  if (dialog.open) return Promise.resolve(false);
  document.querySelector("#confirm-title").textContent = title;
  document.querySelector("#confirm-description").textContent = description;
  const ok = document.querySelector("#confirm-ok"),
    no = document.querySelector("#confirm-cancel");
  ok.textContent = accept;
  no.textContent = cancel;
  dialog.returnValue = "";
  return new Promise((resolve) => {
    const close = () => {
      ok.onclick = no.onclick = null;
      resolve(dialog.returnValue === "ok");
    };
    dialog.addEventListener("close", close, {
      once: true,
    });
    ok.onclick = () => dialog.close("ok");
    no.onclick = () => dialog.close("cancel");
    dialog.showModal();
    no.focus();
  });
}

function groups() {
  return [...document.querySelectorAll("#groups > .editor-group")].map((group) => {
    const name = group.querySelector("[name=category]").value;
    return {
      name,
      subscriptions: [...group.querySelectorAll(".editor")].map((row) => {
        const values = Object.fromEntries(fieldValues(row));
        return {
          ...values,
          id: row.dataset.id,
          category: name,
          amount: Number(values.amount),
          notify_enabled: row.querySelector("[name=notify_enabled]").checked,
        };
      }),
    };
  });
}
// A fieldset cannot be passed to FormData; read its native form controls directly.
function fieldValues(root) {
  return [...root.querySelectorAll("input[name],select[name]")]
    .filter((input) => input.name !== "notify_enabled")
    .map((input) => [input.name, input.value]);
}

function settings() {
  const value = Object.fromEntries(fieldValues(form));
  value.remind_before_days = Number(value.remind_before_days);
  return value;
}

function snapshot() {
  return form ? JSON.stringify(page === "subscriptions" ? groups() : settings()) : "";
}

function labels() {
  for (const entry of document.querySelectorAll("#groups > .editor-group, .editor")) {
    const isGroup = entry.classList.contains("editor-group");
    const value =
      entry.querySelector(isGroup ? "[name=category]" : "[name=name]").value ||
      (isGroup ? "新分类" : "新订阅");
    entry.setAttribute("aria-label", value);
    for (const [action, label] of [
      ["up", "上移"],
      ["down", "下移"],
      ["delete", "删除"],
    ])
      entry
        .querySelector(`.order [data-action=${action}]`)
        .setAttribute("aria-label", `${value}${isGroup ? " 分类" : ""} ${label}`);
  }
}

function createFormController() {
  if (!form) return null;
  const BUSY_STATES = new Set(["submitting", "testing", "importing"]);
  const dirtyFor = (ctx) => snapshot() !== ctx.saved;
  const resolveIdle = (ctx) => (dirtyFor(ctx) ? "dirty" : "clean");

  function renderForm(state, ctx) {
    const busy = BUSY_STATES.has(state);
    const changed = dirtyFor(ctx);
    form.dataset.formState = state;
    form.setAttribute("aria-busy", String(busy));
    if (page === "subscriptions") labels();
    form.querySelector("fieldset").disabled = busy;
    const errorBox = form.querySelector(".error");
    errorBox.textContent = ctx.error;
    errorBox.hidden = !ctx.error;
    form.querySelector(".reload").hidden = state !== "conflict";
    const showSavebar = changed || state === "conflict" || (state === "error" && Boolean(ctx.error));
    form.querySelector(".savebar").style.visibility = showSavebar ? "visible" : "hidden";
    form.querySelector(".dirty").hidden = !changed;
    const saveButton = form.querySelector(".save");
    saveButton.disabled = busy || !changed;
    saveButton.textContent = state === "submitting" ? "保存中…" : "保存";
    if (page === "settings") {
      const importBtn = document.querySelector("#import");
      const exportBtn = document.querySelector("#export");
      importBtn.disabled = exportBtn.disabled = busy || changed;
      const hint = changed ? "请先保存或放弃当前未保存的更改" : "";
      importBtn.title = exportBtn.title = hint;
      const testBtn = document.querySelector("#test-notification");
      testBtn.disabled = busy || !form.elements.notify_url.value.trim();
      testBtn.textContent = state === "testing" ? "发送中…" : "测试通知";
    }
  }

  const machine = createMachine({
    initial: "clean",
    context: { saved: snapshot(), error: "", errorIsAuth: false, beforeLeave: "clean" },
    transitions: {
      clean: {
        EDIT: (ctx) => {
          ctx.error = "";
          ctx.errorIsAuth = false;
          return resolveIdle(ctx);
        },
        TEST_START: (ctx) => {
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "testing";
        },
        IMPORT_START: (ctx) => {
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "importing";
        },
        LEAVE_START: (ctx, _payload, prev) => {
          ctx.beforeLeave = prev;
          return "leaving";
        },
      },
      dirty: {
        EDIT: (ctx) => {
          ctx.error = "";
          ctx.errorIsAuth = false;
          return resolveIdle(ctx);
        },
        SUBMIT: (ctx) => {
          if (!dirtyFor(ctx)) return null;
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "submitting";
        },
        TEST_START: "testing",
        LEAVE_START: (ctx, _payload, prev) => {
          ctx.beforeLeave = prev;
          return "leaving";
        },
      },
      error: {
        EDIT: (ctx) => {
          ctx.error = "";
          ctx.errorIsAuth = false;
          return resolveIdle(ctx);
        },
        REAUTH_SUCCESS: (ctx) => {
          if (!ctx.errorIsAuth) return null;
          ctx.error = "";
          ctx.errorIsAuth = false;
          return resolveIdle(ctx);
        },
        SUBMIT: (ctx) => {
          if (!dirtyFor(ctx)) return null;
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "submitting";
        },
        TEST_START: (ctx) => {
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "testing";
        },
        IMPORT_START: (ctx) => {
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "importing";
        },
        LEAVE_START: (ctx, _payload, prev) => {
          ctx.beforeLeave = prev;
          return "leaving";
        },
      },
      conflict: {
        EDIT: (ctx) => {
          if (!dirtyFor(ctx)) {
            ctx.error = "";
            ctx.errorIsAuth = false;
            return "clean";
          }
          return "conflict";
        },
        SUBMIT: (ctx) => {
          if (!dirtyFor(ctx)) return null;
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "submitting";
        },
        LEAVE_START: (ctx, _payload, prev) => {
          ctx.beforeLeave = prev;
          return "leaving";
        },
      },
      submitting: {
        SUBMIT_SUCCESS: (ctx, payload) => {
          ctx.saved = payload.saved;
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "clean";
        },
        SUBMIT_CONFLICT: (ctx, payload) => {
          ctx.error = payload.message;
          ctx.errorIsAuth = false;
          return "conflict";
        },
        SUBMIT_FAIL: (ctx, payload) => {
          ctx.error = payload.message;
          ctx.errorIsAuth = Boolean(payload.isAuth);
          return "error";
        },
      },
      testing: {
        TEST_DONE: (ctx) => resolveIdle(ctx),
      },
      importing: {
        IMPORT_SUCCESS: (ctx, payload) => {
          ctx.saved = payload.saved;
          ctx.error = "";
          ctx.errorIsAuth = false;
          return "clean";
        },
        IMPORT_FAIL: (ctx) => resolveIdle(ctx),
      },
      leaving: {
        LEAVE_CANCEL: (ctx) => {
          if ((ctx.beforeLeave === "conflict" || ctx.beforeLeave === "error") && dirtyFor(ctx)) {
            return ctx.beforeLeave;
          }
          ctx.error = "";
          ctx.errorIsAuth = false;
          return resolveIdle(ctx);
        },
      },
    },
    onTransition: renderForm,
  });

  return {
    get state() {
      return machine.state;
    },
    send: machine.send,
    isBusy: () => BUSY_STATES.has(machine.state),
    isDirty: () => dirtyFor(machine.context),
    shouldGuardUnload: () =>
      machine.state !== "leaving" && (BUSY_STATES.has(machine.state) || dirtyFor(machine.context)),
    render: () => renderForm(machine.state, machine.context),
  };
}

const formController = createFormController();

async function leave(action) {
  if (formController?.isBusy()) return false;
  if (
    formController?.isDirty() &&
    !(await confirmAction("放弃未保存的更改？", "离开后，这些更改将不会保存。"))
  ) {
    return false;
  }
  formController?.send("LEAVE_START");
  try {
    await action();
    return true;
  } catch (error) {
    formController?.send("LEAVE_CANCEL");
    throw error;
  }
}

const confirmation = document.querySelector("#confirm");
confirmation.addEventListener("keydown", (event) => {
  if (event.key !== "Tab") return;
  const first = document.querySelector("#confirm-cancel"),
    last = document.querySelector("#confirm-ok");
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  }
  if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});
window.addEventListener("beforeunload", (event) => {
  if (formController?.shouldGuardUnload()) {
    event.preventDefault();
    event.returnValue = "";
  }
});
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href]");
  if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button)
    return;
  if (formController?.shouldGuardUnload() && link.origin === location.origin) {
    event.preventDefault();
    void leave(() => location.assign(link.href));
  }
});
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  if (!formController || !formController.isDirty()) location.reload();
  else formController.render();
});

let loggingOut = false;
document.querySelector("#logout")?.addEventListener("click", async () => {
  if (loggingOut) return;
  try {
    await leave(async () => {
      loggingOut = true;
      try {
        await api("/auth/logout", "POST");
      } finally {
        loggingOut = false;
      }
      location.reload();
    });
  } catch (error) {
    feedback(error.message, true);
  }
});

const loginForm = document.querySelector("#login-form");
if (loginForm) {
  function renderLogin(state, ctx) {
    const submitting = state === "submitting";
    const button = loginForm.querySelector("button");
    const errorBox = loginForm.querySelector(".error");
    loginForm.dataset.formState = state;
    loginForm.setAttribute("aria-busy", String(submitting));
    button.disabled = submitting;
    button.textContent = submitting ? "登录中…" : "登录";
    errorBox.textContent = ctx.error;
    errorBox.hidden = !ctx.error;
  }
  const loginMachine = createMachine({
    initial: "idle",
    context: { error: "" },
    transitions: {
      idle: {
        SUBMIT: (ctx) => {
          ctx.error = "";
          return "submitting";
        },
      },
      submitting: {
        SUCCESS: (ctx) => {
          ctx.error = "";
          return "idle";
        },
        FAIL: (ctx, payload) => {
          ctx.error = payload.message;
          return "idle";
        },
      },
    },
    onTransition: renderLogin,
  });
  loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!loginMachine.send("SUBMIT")) return;
    try {
      await api("/auth/login", "POST", {
        password: loginForm.elements.password.value,
      });
      loginMachine.send("SUCCESS");
      location.reload();
    } catch (error) {
      loginMachine.send("FAIL", { message: error.message });
    }
  });
}

reauthOpen.addEventListener("click", () => reauthMachine.send("OPEN"));
reauthCancel.addEventListener("click", () => reauthMachine.send("DISMISS"));
reauthForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!reauthMachine.send("SUBMIT")) return;
  try {
    await api("/auth/login", "POST", {
      password: reauthForm.elements.password.value,
    });
    reauthMachine.send("SUCCESS");
  } catch (error) {
    reauthMachine.send("FAIL", { message: error.message });
  }
});
reauth.addEventListener("close", () => {
  reauthForm.reset();
  if (reauthMachine.state === "prompting") reauthMachine.send("DISMISS");
});

if (formController) {
  window.addEventListener("barque:authenticated", () => formController.send("REAUTH_SUCCESS"));
  form.addEventListener("input", (event) => {
    if (event.target.name === "currency") event.target.value = event.target.value.toUpperCase();
    formController.send("EDIT");
  });
  form.addEventListener("change", () => formController.send("EDIT"));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = form.querySelector(".save");
    const focused = document.activeElement;
    if (!formController.send("SUBMIT")) return;
    const payload =
      page === "subscriptions"
        ? {
            categories: groups(),
            revision: form.dataset.revision,
          }
        : settings();
    try {
      const result = await api(
        page === "subscriptions" ? "/subscription-groups" : "/settings",
        "PUT",
        payload,
      );
      if (page === "subscriptions") applyGroups(result);
      else applySettings(result);
      formController.send("SUBMIT_SUCCESS", { saved: snapshot() });
      feedback("已保存");
    } catch (error) {
      if (
        page === "subscriptions" &&
        (error.status === 409 || error.code === "revision_conflict")
      ) {
        formController.send("SUBMIT_CONFLICT", { message: error.message });
      } else {
        formController.send("SUBMIT_FAIL", {
          message: error.message,
          isAuth: error.status === 401 || error.code === "unauthorized",
        });
      }
    } finally {
      // Restore lost focus without interrupting navigation or reauthentication.
      if (
        form.contains(focused) &&
        (document.activeElement === document.body || document.activeElement === button) &&
        !document.querySelector("dialog[open]")
      ) {
        const target =
          focused.matches(":enabled") && getComputedStyle(focused).visibility !== "hidden"
            ? focused
            : form.querySelector("fieldset input, [data-action=add-group]");
        target?.focus({ preventScroll: target === focused });
      }
    }
  });
  form
    .querySelector(".reload")
    .addEventListener("click", () => void leave(() => location.reload()));
  formController.render();
}

function orderActions() {
  for (const container of document.querySelectorAll("#groups, .editors")) {
    [...container.children].forEach((entry, index, entries) => {
      const actions = entry.querySelector(".order");
      if (!actions) return;
      actions.querySelector("[data-action=up]").disabled = index === 0;
      actions.querySelector("[data-action=down]").disabled = index === entries.length - 1;
    });
  }
}

function applyGroups(result) {
  form.dataset.revision = result.revision;
  [...document.querySelectorAll("#groups > .editor-group")].forEach((group, i) => {
    const value = result.categories[i];
    group.querySelector("[name=category]").value = value.name;
    [...group.querySelectorAll(".editor")].forEach((row, j) => {
      const item = value.subscriptions[j];
      row.dataset.id = item.id;
      for (const input of row.querySelectorAll("[name]")) {
        if (input.type === "checkbox") input.checked = item[input.name];
        else input.value = item[input.name];
      }
    });
  });
  orderActions();
}

if (page === "subscriptions") {
  orderActions();
  const names = new Intl.DisplayNames(["zh-CN"], {
    type: "currency",
  });
  for (const option of document.querySelectorAll("#currencies option"))
    option.textContent = names.of(option.value) || option.textContent;
  form.addEventListener("click", (event) => {
    const button = event.target.closest("[data-action]");
    if (!button || formController.isBusy()) return;
    const action = button.dataset.action;
    let focusTarget;
    if (action === "add-group" || action === "add-subscription") {
      const fragment = document
        .querySelector(
          action === "add-group" ? "#group-template" : "#subscription-template",
        )
        .content.cloneNode(true);
      const root = fragment.firstElementChild;
      if (action === "add-subscription") {
        root.dataset.id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
          byte.toString(16).padStart(2, "0"),
        ).join("");
        const today = new Date();
        root.querySelector("[name=payment_date]").value =
          `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
      }
      const target =
        action === "add-group"
          ? document.querySelector("#groups")
          : button.closest(".editor-group").querySelector(".editors");
      target.append(fragment);
      root.querySelector("input").focus();
    } else {
      const entry = button.closest(".editor, .editor-group");
      if (action === "delete") {
        const sibling = entry.nextElementSibling || entry.previousElementSibling;
        focusTarget =
          sibling?.querySelector("input") ||
          (entry.classList.contains("editor")
            ? entry.closest(".editor-group").querySelector("[data-action=add-subscription]")
            : form.querySelector("[data-action=add-group]"));
        entry.remove();
      }
      if (action === "up" && entry.previousElementSibling)
        entry.previousElementSibling.before(entry);
      if (action === "down" && entry.nextElementSibling) entry.nextElementSibling.after(entry);
      if (action === "up" || action === "down") focusTarget = button;
    }
    orderActions();
    formController.send("EDIT");
    if (focusTarget) {
      if (focusTarget.disabled)
        focusTarget = focusTarget.closest(".editor, .editor-group").querySelector("input");
      focusTarget.focus();
    }
  });
}

function applySettings(result) {
  for (const [key, value] of Object.entries(result))
    if (form.elements[key]) form.elements[key].value = value;
}

if (page === "settings") {
  document.querySelector("#test-notification").addEventListener("click", async () => {
    const url = form.elements.notify_url.value;
    if (!formController.send("TEST_START")) return;
    try {
      await api("/test-notification", "POST", {
        notify_url: url,
      });
      feedback("已发送");
    } catch (error) {
      feedback(error.message, true);
    } finally {
      formController.send("TEST_DONE");
    }
  });
  document.querySelector("#export").addEventListener("click", async () => {
    try {
      const data = await api("/configuration"),
        url = URL.createObjectURL(
          new Blob([JSON.stringify(data, null, 2)], {
            type: "application/json",
          }),
        );
      const link = document.createElement("a");
      link.href = url;
      link.download = "barque-config.json";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      feedback(error.message, true);
    }
  });
  const input = document.querySelector("#import-file");
  document.querySelector("#import").addEventListener("click", () => input.click());
  input.addEventListener("change", async () => {
    const file = input.files[0];
    input.value = "";
    if (!file || formController.isBusy()) return;
    let value;
    try {
      if (file.size > 2 * 1024 * 1024) throw new Error();
      value = JSON.parse(await file.text());
      if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
    } catch {
      feedback("无法读取配置文件，请选择有效的 JSON 文件（不超过 2 MB）", true);
      return;
    }
    if (
      !(await confirmAction(
        "导入并覆盖配置？",
        "当前应用设置和订阅将被文件中的配置覆盖。此操作无法撤销。",
        "确认导入",
        "取消",
      ))
    )
      return;
    if (!formController.send("IMPORT_START")) return;
    try {
      applySettings(await api("/configuration", "PUT", value));
      formController.send("IMPORT_SUCCESS", { saved: snapshot() });
      feedback("配置已导入并生效");
    } catch (error) {
      formController.send("IMPORT_FAIL");
      feedback(error.message, true);
    }
  });
}

if (page === "home") {
  function formatMoney() {
    for (const element of document.querySelectorAll("[data-money]")) {
      const value = Number(element.dataset.money),
        currency = element.dataset.currency || "CNY";
      const compact = element.hasAttribute("data-compact") && Math.abs(value) >= 1000000;
      element.textContent = new Intl.NumberFormat("zh-CN", {
        style: "currency",
        currency,
        notation: compact ? "compact" : "standard",
      }).format(value);
    }
  }

  function times() {
    for (const time of document.querySelectorAll("time")) {
      const value = new Date(time.textContent);
      if (!Number.isNaN(value.valueOf())) time.textContent = value.toLocaleString("zh-CN");
    }
  }

  function controlKey(control) {
    return `${control.dataset.id}:${control.dataset.payment}:${control.dataset.renewal}`;
  }

  function renderDashboard(state, ctx) {
    const root = document.querySelector("#dashboard");
    if (!root) return;
    const toggling = state === "toggling";
    root.dataset.dashboardState = state;
    root.dataset.syncState = ctx.syncState;
    root.setAttribute("aria-busy", String(state !== "idle"));
    root.querySelectorAll(".renew").forEach((control) => {
      control.disabled = toggling;
      if (toggling && ctx.activeKey && controlKey(control) === ctx.activeKey) {
        control.setAttribute("aria-busy", "true");
      } else {
        control.removeAttribute("aria-busy");
      }
    });
  }

  const dashboardMachine = createMachine({
    initial: "idle",
    context: { syncState: "fresh", activeKey: null },
    transitions: {
      idle: {
        REFRESH_START: "refreshing",
        TOGGLE_START: (ctx, payload) => {
          ctx.activeKey = payload.activeKey;
          return "toggling";
        },
      },
      refreshing: {
        REFRESH_OK: (ctx) => {
          ctx.syncState = "fresh";
          return "idle";
        },
        REFRESH_FAIL: (ctx) => {
          ctx.syncState = "stale";
          return "idle";
        },
        TOGGLE_START: (ctx, payload) => {
          ctx.activeKey = payload.activeKey;
          return "toggling";
        },
      },
      toggling: {
        REFRESH_OK: (ctx) => {
          ctx.syncState = "fresh";
          return "toggling";
        },
        REFRESH_FAIL: (ctx) => {
          ctx.syncState = "stale";
          return "toggling";
        },
        TOGGLE_DONE: (ctx) => {
          ctx.activeKey = null;
          return "idle";
        },
      },
    },
    onTransition: renderDashboard,
  });

  let lastMarkup = null;
  let refreshing = null,
    timer;

  async function refresh() {
    if (refreshing) return refreshing;
    dashboardMachine.send("REFRESH_START");
    refreshing = (async () => {
      try {
        const response = await fetch("/", {
          headers: {
            "X-Barque-Fragment": "dashboard",
          },
          signal: AbortSignal.timeout(30000),
        });
        if (response.status === 401) {
          requireLogin();
          throw new ApiError("请重新登录", 401, "unauthorized");
        }
        if (!response.ok) throw new Error("无法加载订阅，请刷新后重试");
        const markup = await response.text();
        if (markup !== lastMarkup) {
          const doc = new DOMParser().parseFromString(markup, "text/html"),
            next = doc.querySelector("#dashboard");
          if (!next) {
            requireLogin();
            throw new ApiError("请重新登录", 401, "unauthorized");
          }
          const scroll = window.scrollY;
          const focused = document.activeElement?.closest(".renew")?.dataset;
          document.querySelector("#dashboard").replaceWith(next);
          renderDashboard(dashboardMachine.state, dashboardMachine.context);
          times();
          formatMoney();
          if (focused) {
            [...document.querySelectorAll(".renew")]
              .find(
                (control) =>
                  control.dataset.id === focused.id &&
                  control.dataset.payment === focused.payment &&
                  control.dataset.renewal === focused.renewal,
              )
              ?.focus({ preventScroll: true });
          }
          window.scrollTo({
            top: scroll,
            behavior: "instant",
          });
          lastMarkup = markup;
        }
        dashboardMachine.send("REFRESH_OK");
      } catch (error) {
        dashboardMachine.send("REFRESH_FAIL");
        throw error;
      }
    })().finally(() => {
      refreshing = null;
    });
    return refreshing;
  }

  times();
  formatMoney();
  renderDashboard(dashboardMachine.state, dashboardMachine.context);

  document.addEventListener("click", async (event) => {
    const button = event.target.closest(".renew");
    if (!button || dashboardMachine.state === "toggling") return;
    const original = {
      id: button.dataset.id,
      payment: button.dataset.payment,
      renewal: button.dataset.renewal,
      pressed: button.getAttribute("aria-pressed"),
    };
    const activeKey = controlKey(button);
    let completed = false;
    if (!dashboardMachine.send("TOGGLE_START", { activeKey })) return;
    try {
      if (refreshing) await refreshing.catch(() => {});
      const current = [...document.querySelectorAll(".renew")].find(
        (control) => control.dataset.id === original.id,
      );
      if (
        !current ||
        current.dataset.payment !== original.payment ||
        current.dataset.renewal !== original.renewal ||
        current.getAttribute("aria-pressed") !== original.pressed
      ) {
        throw new Error("订阅状态已更新，请重新操作");
      }
      await api("/renewal-status", "PUT", {
        subscription_id: current.dataset.id,
        payment_date: current.dataset.payment,
        renewal_date: current.dataset.renewal,
        renewed: current.getAttribute("aria-pressed") !== "true",
      });
      completed = true;
      // The write succeeded; a failed refresh must not invite another submission.
      await refresh().catch(() => {});
    } catch (error) {
      feedback(error.message, true);
    } finally {
      dashboardMachine.send("TOGGLE_DONE");
      if (completed) {
        [...document.querySelectorAll(".renew")]
          .find((control) => controlKey(control) === activeKey)
          ?.focus({ preventScroll: true });
      }
    }
  });

  function schedule() {
    if (document.hidden || dashboardMachine.state === "toggling") return;
    clearTimeout(timer);
    timer = setTimeout(() => refresh().catch(() => {}), 100);
  }
  window.addEventListener("barque:authenticated", schedule);
  setInterval(schedule, 60000);
  window.addEventListener("focus", schedule);
  document.addEventListener("visibilitychange", schedule);
}
