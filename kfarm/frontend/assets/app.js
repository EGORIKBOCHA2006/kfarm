import { createCatalogView } from "./views/catalog.js";
import { createJobViews, range } from "./views/jobs.js";
import { $, blank, button, el, panel, showFeedback, table, time } from "./shared/ui.js";
import { connectionPanel } from "./views/status.js";
import { createWorkerViews } from "./views/workers.js";

const state = { token: null, account: null, tab: "overview", job: null, workers: [], filter: "", after: "-1", eventFilter: {} };
const roles = { administrator: "Администратор", operator: "Оператор", viewer: "Наблюдатель" };

const captions = {
  videos: ["Видео", "Найденные материалы и хосты хранения"],
  overview: ["Обзор", "Задания и ресурсы вашего парка"],
  jobs: ["Задания", "Проверка диапазонов и очередь загрузок"],
  workers: ["Серверы", "Виртуальные машины и состояние агентов"],
  audit: ["Аудит", "История действий в вашем кабинете"],
  users: ["Пользователи", "Хосты и видео по владельцам"]
};

async function api(path, { method = "GET", data, blob = false } = {}) {
  const headers = {};
  const requestToken = state.token;
  if (requestToken) headers.Authorization = "Bearer " + requestToken;
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch("/api" + path, { method, headers, body: data === undefined ? undefined : JSON.stringify(data) });
  if (!response.ok) {
    if (response.status === 401 && requestToken && state.token === requestToken) signOut();
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "Запрос не выполнен");
  }
  return blob ? response.blob() : response.json();
}

function signOut() {
  state.token = null;
  state.account = null;
  state.job = null;
  state.workers = [];
  if ($("#dialog").open) $("#dialog").close();
  $("#shell").hidden = true;
  $("#login-screen").hidden = false;
  $("#login-form").reset();
  $("#login-form input").focus();
}

let registering = false;

$("#register-toggle").addEventListener("click", () => {
  registering = !registering;
  const form = $("#login-form");
  const password = form.elements.password;
  $("#login-title").textContent = registering ? "Регистрация" : "Вход в кабинет";
  form.querySelector('[type="submit"]').textContent = registering ? "Зарегистрироваться" : "Войти";
  $("#register-toggle").textContent = registering ? "Вернуться ко входу" : "Создать аккаунт";
  $("#login-error").textContent = "";
  password.value = "";
  password.autocomplete = registering ? "new-password" : "current-password";
  password.minLength = registering ? 8 : 1;
  password.placeholder = registering ? "Не менее 8 символов" : "";
  form.elements.username.focus();
});

api("/registration").then(({enabled}) => { $("#register-toggle").hidden = !enabled; }).catch(() => {});

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('[type="submit"]');
  submit.disabled = true;
  $("#login-error").textContent = "";
  try {
    const data = Object.fromEntries(new FormData(form));
    if (registering) {
      await api("/registration", {method: "POST", data});
      $("#register-toggle").click();
    }
    const { token, ...account } = await api("/login", { method: "POST", data });
    state.token = token;
    state.account = account;
    $('[data-tab="users"]').hidden = !admin();
    $("#account-name").textContent = account.username;
    $("#account-role").textContent = roles[account.role];
    $("#avatar").textContent = account.username[0].toUpperCase();
    $("#login-screen").hidden = true;
    $("#shell").hidden = false;
    form.reset();
    await navigate("overview");
  } catch (error) {
    $("#login-error").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});

$("#logout").addEventListener("click", async () => {
  try {
    await api("/logout", { method: "POST" });
  } finally {
    signOut();
  }
});
$("#close").addEventListener("click", () => $("#dialog").close());
$("#dialog").addEventListener("close", () => $("#dialog-body").replaceChildren());
document.querySelectorAll("nav button").forEach((node) => {
  node.addEventListener("click", () => navigate(node.dataset.tab));
});

const writable = () => state.account?.role !== "viewer";
const admin = () => state.account?.role === "administrator";

async function mutate(path, method = "POST", data) {
  try {
    await api(path, { method, data });
    showFeedback("Изменения сохранены", true);
    await refresh(true);
  } catch (error) {
    showFeedback(error.message);
  }
}

function auditTable(entries) {
  return panel("Последние действия", table(["Время", "Действие", "Результат", "Объект"], entries.map((entry) => [
    time(entry.time), entry.operation, entry.result, entry.job_id || entry.worker_id || "Сессия"
  ]), "История пуста"));
}

function bindForm(form, path, method, build, onSaved) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = form.querySelector('button[type="submit"]');
    $("#dialog-error").textContent = "";
    submit.disabled = true;
    try {
      const result = await api(path, { method, data: build(new FormData(form)) });
      $("#dialog").close();
      if (onSaved) await onSaved(result);
      else {
        showFeedback("Изменения сохранены", true);
        await refresh(true);
      }
    } catch (error) {
      $("#dialog-error").textContent = error.message;
    } finally {
      submit.disabled = false;
    }
  });
}

const themeButton = $("#theme-toggle");
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  themeButton.textContent = theme === "light" ? "Тёмная тема" : "Светлая тема";
}
applyTheme(localStorage.getItem("kfarm-theme") || "dark");
themeButton.addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  localStorage.setItem("kfarm-theme", next);
  applyTheme(next);
});

let generation = 0;
let refreshInProgress = false;
async function navigate(tab, job = null, owner = null) {
  state.tab = tab;
  state.job = job;
  state.owner = owner;
  state.videoOffset = 0;
  state.filter = "";
  state.after = "-1";
  state.eventFilter = {};
  for (const node of document.querySelectorAll("nav [data-tab]")) {
    if (node.dataset.tab === tab) node.setAttribute("aria-current", "page");
    else node.removeAttribute("aria-current");
  }
  showFeedback();
  await refresh(true);
}

async function loadPage({ tab, job, owner, filter, after, eventFilter, videoOffset }) {
  const offset = videoOffset || 0;
  const workerPath = owner ? "/workers?owner_id=" + owner.id : "/workers";
  const workers = api(workerPath);

  if (job) {
    const path = "/jobs/" + job;
    const items = new URLSearchParams({ status: filter, after });
    const dates = new Set(["since", "until"]);
    const events = new URLSearchParams();
    for (const [key, value] of Object.entries(eventFilter)) {
      if (value) events.set(key, dates.has(key) ? new Date(value).toISOString() : value);
    }
    const [fleet, detail, results, log] = await Promise.all([
      workers, api(path), api(path + "/items?" + items), api(path + "/events?" + events),
    ]);
    return { workers: fleet, detail, results, log };
  }

  if (tab === "overview" || tab === "workers") {
    const [fleet, status, jobs] = await Promise.all([
      workers, api("/status"), tab === "overview" ? api("/jobs") : null,
    ]);
    return { workers: fleet, rows: jobs, status };
  }

  let rows;
  switch (tab) {
    case "audit": rows = api("/audit"); break;
    case "videos": rows = api("/videos?offset=" + offset); break;
    case "users":
      rows = owner
        ? api("/videos?" + new URLSearchParams({ owner_id: owner.id, offset }))
        : api("/users");
      break;
    default: rows = api("/jobs");
  }
  const [fleet, data] = await Promise.all([workers, rows]);
  return { workers: fleet, rows: data };
}

function renderPage({ tab, job, owner }, page) {
  const actions = $("#actions");
  actions.replaceChildren();
  if (job) return jobDetail(page.detail, page.results, page.log);

  switch (tab) {
    case "overview":
    case "jobs":
      if (writable()) actions.append(button("+ Новое задание", () => jobForm(), "primary"));
      return tab === "overview"
        ? [connectionPanel(page.status), ...dashboard(page.rows)]
        : panel("Все задания", jobsTable(page.rows));
    case "workers":
      if (writable()) {
        const addWorker = button("+ Добавить ВМ", () => workerForm(), "primary");
        addWorker.disabled = !page.status.worker_enrollment;
        actions.append(addWorker);
      }
      return [
        !page.status.worker_enrollment
          ? panel("Подключение ВМ", el("ul", { class: "enrollment-issues" },
              page.status.worker_enrollment_issues.map((message) => el("li", {}, message))))
          : null,
        fleet(page.workers) || panel("Ваш парк", blank("Подключите первую виртуальную машину")),
      ].filter(Boolean);
    case "videos":
      return videoCatalog(page.rows);
    case "users":
      if (owner) {
        actions.append(button("К пользователям", () => navigate("users")));
        return [panel("Хосты", fleet(page.workers) || blank("У пользователя пока нет ВМ")), videoCatalog(page.rows)];
      }
      return panel("Аккаунты", table(["Пользователь", "Роль", ""], page.rows.map((person) => [
        person.username, roles[person.role], button("Открыть карточку", () => navigate("users", null, person)),
      ]), "Пользователей пока нет"));
    default:
      return auditTable(page.rows);
  }
}

function updateHeader({ tab, owner }, detail) {
  const [title, description] = captions[tab];
  $("#page-title").textContent = detail?.name || owner?.username || title;
  $("#breadcrumb").textContent = "Личный кабинет / " + (detail ? "Задания" : title);
  const scope = detail && ("Диапазон " + range(detail) + (detail.source === "kinescope" ? " · Kinescope" : ""));
  $("#page-description").textContent = scope || (owner ? roles[owner.role] : description);
}

function updateConnection(online) {
  const indicator = $("#connection");
  indicator.classList.toggle("off", !online);
  indicator.lastChild.textContent = online ? "Данные актуальны" : "Нет обновлений";
}

async function refresh(force = false) {
  const focus = document.activeElement;
  if (!state.token) return;
  if (!force && (refreshInProgress || $("#dialog").open ||
      ($("#view").contains(focus) && focus.matches("input, select, textarea")))) return;

  refreshInProgress = true;
  const turn = ++generation;
  const route = { ...state };
  try {
    const page = await loadPage(route);
    if (turn !== generation || route.token !== state.token) return;

    state.workers = page.workers;
    updateHeader(route, page.detail);
    updateConnection(true);
    const active = document.activeElement;
    const focusArea = !force && [$("#actions"), $("#view")].find((node) => node.contains(active));
    const focusItems = "button, input, select, summary";
    const focusIndex = focusArea ? [...focusArea.querySelectorAll(focusItems)].indexOf(active) : -1;
    const content = renderPage(route, page);
    $("#view").replaceChildren(...[content].flat());
    if (focusIndex >= 0) focusArea.querySelectorAll(focusItems)[focusIndex]?.focus({ preventScroll: true });
  } catch (error) {
    if (turn !== generation || route.token !== state.token) return;
    updateConnection(false);
    if (force) showFeedback(error.message);
  } finally {
    if (turn === generation) refreshInProgress = false;
  }
}

const { dashboard, jobsTable, jobDetail, jobForm } = createJobViews({
  api, state, navigate, refresh, mutate, writable, bindForm,
});
const { fleet, workerForm } = createWorkerViews({ api, mutate, writable, admin, bindForm });
const { videoCatalog } = createCatalogView({ state, refresh, mutate, writable });

setInterval(() => refresh(), 4000);
