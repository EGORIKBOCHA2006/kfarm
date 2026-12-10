"use strict";

const $ = (selector) => document.querySelector(selector);
const state = { token: null, account: null, tab: "overview", job: null, workers: [], filter: "", after: "-1", eventFilter: {} };
const roles = { administrator: "Администратор", operator: "Оператор", viewer: "Наблюдатель" };
const labels = {
  created: "Создано", validating: "Проверка", running: "В работе", pausing: "Пауза после блока", paused: "На паузе",
  stopped: "Остановлено", completed: "Завершено", failed: "Ошибка", online: "В сети", offline: "Нет связи",
  configuring: "Настраивается", not_found: "Не найдено", forbidden: "Доступ закрыт", found: "Найдено",
  skipped: "Пропущено", download_queued: "В очереди", downloading: "Загружается", rate_limited: "Лимит запросов",
  retry_wait: "Ожидает повтора", pending: "Ожидает", checking: "Проверяется", cancelled: "Отменено"
};
const tones = {
  running: "good", completed: "good", online: "good", failed: "bad", offline: "bad", forbidden: "bad",
  paused: "warn", pausing: "warn", configuring: "warn", rate_limited: "warn"
};
const captions = {
  videos: ["Видео", "Найденные материалы и хосты хранения"],
  overview: ["Обзор", "Задания и ресурсы вашего парка"],
  jobs: ["Задания", "Проверка диапазонов и очередь загрузок"],
  workers: ["Серверы", "Виртуальные машины и состояние агентов"],
  audit: ["Аудит", "История действий в вашем кабинете"],
  users: ["Пользователи", "Хосты и видео по владельцам"]
};

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value !== null && value !== undefined) node.setAttribute(name, value);
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined) node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

function button(text, handler, className = "") {
  return el("button", { type: "button", class: className, onclick: handler }, text);
}

function showFeedback(text = "", success = false) {
  $("#feedback").textContent = text;
  $("#feedback").classList.toggle("success", success);
}

async function api(path, { method = "GET", data, blob = false } = {}) {
  const headers = {};
  if (state.token) headers.Authorization = "Bearer " + state.token;
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch("/api" + path, { method, headers, body: data === undefined ? undefined : JSON.stringify(data) });
  if (!response.ok) {
    if (response.status === 401 && state.token) signOut();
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
  password.minLength = registering ? 12 : 1;
  password.placeholder = registering ? "Не менее 12 символов" : "";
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

const num = (value) => value === null || value === undefined ? "—" : new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(value);
const bytes = (value) => {
  if (value === null || value === undefined) return "—";
  if (value === 0) return "0 Б";
  const step = Math.min(4, Math.max(0, Math.floor(Math.log(value) / Math.log(1024))));
  return num(value / 1024 ** step) + " " + ["Б", "КиБ", "МиБ", "ГиБ", "ТиБ"][step];
};
const time = (value) => value ? new Date(value).toLocaleString("ru-RU") : "—";
const interval = (value) => value === null || value === undefined ? "—" : value < 60 ? num(value) + " с" : num(Math.round(value / 60)) + " мин";
const pill = (value) => el("span", { class: "pill " + (tones[value] || "") }, labels[value] || value);
const writable = () => state.account?.role !== "viewer";
const admin = () => state.account?.role === "administrator";

function metric(label, value) {
  return el("div", { class: "metric" }, el("small", {}, label), el("strong", {}, value));
}

function definitions(rows) {
  return el("dl", {}, rows.flatMap(([label, value]) => [el("dt", {}, label), el("dd", {}, value)]));
}

function panel(title, body, controls = null) {
  return el("section", { class: "panel" }, el("div", { class: "panel-head" }, el("h2", {}, title), controls), body);
}

function blank(text) {
  return el("div", { class: "blank" }, text);
}

function table(columns, rows, empty) {
  if (!rows.length) return blank(empty);
  return el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, columns.map((column) => el("th", { scope: "col" }, column)))),
    el("tbody", {}, rows.map((row) => el("tr", {}, row.map((value) => el("td", {}, value)))))));
}

function bar(value) {
  if (value === null) return "Открытый";
  return el("div", { class: "progress" }, el("progress", { value, max: 100, "aria-label": "Прогресс" }), num(value) + "%");
}

function range(job) {
  return "[" + job.range_start + ", " + (job.range_end ?? "") + "]";
}

function jobsTable(jobs) {
  return table(["Задание", "Диапазон", "Статус", "Прогресс", "Проверено", "Файлы", "Скорость"], jobs.map((job) => [
    button(job.name, () => navigate("jobs", job.id), "link"), range(job), pill(job.state), bar(job.percent),
    num(job.checked), num(job.done), num(job.rate) + " ID/с"
  ]), "Пока нет заданий");
}

function dashboard(jobs) {
  const sum = (field) => jobs.reduce((total, job) => total + Number(job[field] || 0), 0);
  return [
    el("div", { class: "summary" }, metric("ВМ в сети", state.workers.filter((item) => item.online).length + " / " + state.workers.length),
      metric("Активные потоки", num(sum("active_threads"))), metric("Проверено ID", num(sum("checked"))), metric("Загружено", bytes(sum("bytes")))),
    panel("Последние задания", jobsTable(jobs.slice(0, 7)), button("Все задания", () => navigate("jobs"), "quiet")),
    panel("Состояние парка", table(["ВМ", "Агент", "Свободный диск", "Очередь на ВМ"], state.workers.map((worker) => [
      button(worker.name, () => navigate("workers"), "link"), pill(workerStatus(worker)), bytes(worker.metrics.disk_free), num(worker.active.length)
    ]), "В парке пока нет ВМ"))
  ];
}

const actionLabels = { start: "Запустить", pause: "Пауза", resume: "Продолжить", stop: "Остановить", "retry-errors": "Повторить ошибки" };
const jobActions = { created: ["start", "stop"], running: ["pause", "stop", "retry-errors"], pausing: ["resume", "stop"],
  paused: ["resume", "stop"], completed: ["retry-errors"] };

async function mutate(path, method = "POST", data) {
  try {
    await api(path, { method, data });
    showFeedback("Изменения сохранены", true);
    await refresh(true);
  } catch (error) {
    showFeedback(error.message);
  }
}

function eventTable(rows) {
  return table(["Время", "Операция", "Результат", "ID видео", "Код", "Компонент"], rows.map((event) => [
    time(event.time), event.operation, labels[event.result] || event.result, event.external_id ?? "—",
    event.code || "—", event.component
  ]), "Событий пока нет");
}

function jobDetail(job, results, events) {
  if (writable()) {
    for (const action of jobActions[job.state] || []) {
      const run = () => mutate("/jobs/" + job.id + "/" + action);
      $("#actions").append(button(actionLabels[action], action === "stop" ? () => {
        openDialog("Остановить задание", el("div", { class: "actions" },
          button("Остановить", () => { $("#dialog").close(); run(); }, "danger")));
      } : run, action === "start" || action === "resume" ? "primary" : action === "stop" ? "danger" : ""));
    }
    $("#actions").append(button("Настройки", () => jobForm(job)));
  }
  const opts = Object.entries(labels).filter(([key]) =>
    ["found", "not_found", "forbidden", "skipped", "completed", "failed", "download_queued", "downloading", "rate_limited", "retry_wait", "cancelled"].includes(key));
  const select = el("select", { "aria-label": "Фильтр результатов", onchange: (event) => {
    state.filter = event.target.value; state.after = "-1"; refresh(true);
  } }, el("option", { value: "" }, "Все статусы"), opts.map(([value, name]) =>
    el("option", { value, selected: value === state.filter ? "" : null }, name)));
  const controls = el("div", { class: "filter" }, select,
    button("CSV", () => downloadExport(job.id)), state.after !== "-1" ? button("К началу", () => { state.after = "-1"; refresh(true); }) : null,
    results.length === 100 ? button("Следующие", () => { state.after = results.at(-1).external_id; refresh(true); }) : null);
  const eventForm = el("form", { class: "filter", onsubmit: (event) => {
    event.preventDefault();
    state.eventFilter = Object.fromEntries(new FormData(event.currentTarget).entries());
    refresh(true);
  } }, field("Код результата", "status", "", state.eventFilter.status || ""), field("ID видео", "external_id", "", state.eventFilter.external_id || ""),
    field("С", "since", "", state.eventFilter.since || "", "datetime-local"),
    field("По", "until", "", state.eventFilter.until || "", "datetime-local"),
    el("button", { type: "submit" }, "Фильтр"), button("Сбросить", () => { state.eventFilter = {}; refresh(true); }));
  return [
    el("div", { class: "summary" }, metric("Проверено ID", num(job.checked) + " / " + (job.total ?? "∞")),
      metric("Найдено / загрузки", num(job.found) + " / " + num(job.done)), metric("Загружено", bytes(job.bytes)),
      metric("Осталось времени", interval(job.eta))),
    panel("Ход выполнения", el("div", { class: "worker" }, bar(job.percent), definitions([
      ["Текущая / средняя проверка", num(job.rate) + " / " + num(job.average_rate) + " ID/с"],
      ["Текущая / средняя загрузка", bytes(job.bytes_rate) + " / " + bytes(job.average_bytes_rate) + " /с"],
      ["Активные ВМ / потоки", num(job.active_workers) + " / " + num(job.active_threads)],
      ["Активные загрузки", num(job.downloading)], ["Очередь / возраст старейшей записи", num(job.queue_size) + " / " + interval(job.oldest_seconds)],
      ["Повторы / ошибки", num(job.retries) + " / " + num(job.errors)],
      ["HTTP за 10 минут", Object.entries(job.http_statuses || {}).map(([status, count]) => status + " × " + num(count)).join(" · ") || "—"],
      ["Среднее время проверки / загрузки", num(job.scan_ms) + " / " + num(job.download_ms) + " мс"], ["Причина остановки", job.stop_reason || "—"]
    ]), (job.alerts || []).map((message) => el("div", { class: "callout" }, message))), pill(job.state)),
    panel("Результаты", table(["ID", "Название", "Статус", "HTTP", "Размер", "ВМ"], results.map((item) => [
      item.external_id, item.data?.title || "—", pill(item.status), item.http_status ?? "—", bytes(item.bytes), item.worker || "—"
    ]), "Результатов пока нет"), controls),
    panel("Журнал задания", eventTable(events), eventForm)
  ];
}

async function downloadExport(id) {
  try {
    const file = await api("/jobs/" + id + "/export?" + new URLSearchParams({ status: state.filter, after: state.after }), { blob: true });
    const target = URL.createObjectURL(file);
    const link = el("a", { href: target, download: "kfarm-results.csv" });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(target), 1000);
  } catch (error) {
    showFeedback(error.message);
  }
}

function workerStatus(worker) {
  if (worker.provision_state === "configuring" || worker.provision_state === "failed") return worker.provision_state;
  return worker.online ? "online" : "offline";
}

function workerCard(worker, open) {
  const m = worker.metrics;
  const active = worker.active;
  const downloads = active.filter((work) => work.kind === "download");
  const controls = [];
  if (writable()) {
    controls.push(button("Параметры", () => workerSettings(worker)),
      button(worker.enabled ? "Отключить" : "Включить",
        () => mutate("/workers/" + worker.id, "PATCH", { enabled: !worker.enabled })));
  }
  if (writable() && worker.host && worker.provision_state !== "configuring") {
    controls.push(button("Перенастроить", () => workerForm(worker)));
  }
  controls.push(button("События", async () => {
    try {
      openDialog("События ВМ " + worker.name, eventTable(await api("/workers/" + worker.id + "/events")));
    } catch (error) {
      showFeedback(error.message);
    }
  }, "quiet"));
  return el("article", { class: "worker" },
    el("header", {}, el("div", {}, el("h2", {}, worker.name), el("small", {}, worker.host || "Ручное подключение")), pill(workerStatus(worker))),
    el("div", { class: "worker-metrics" },
      el("div", {}, el("small", {}, "CPU"), el("strong", {}, m.cpu === undefined ? "—" : num(m.cpu) + "%")),
      el("div", {}, el("small", {}, "RAM"), el("strong", {}, m.ram_percent === undefined ? "—" : num(m.ram_percent) + "%")),
      el("div", {}, el("small", {}, "Свободный диск"), el("strong", {}, bytes(m.disk_free)))),
    (worker.online || worker.provision_state === "configured" ? worker.alerts : worker.alerts.filter((a) => a !== "Нет heartbeat"))
      .map((alert) => el("div", { class: "callout" }, alert)),
    el("details", { "data-worker-details": worker.id, open: open ? "" : null }, el("summary", {}, "Ресурсы и операции"), definitions([
      ["Последний heartbeat", time(worker.heartbeat)], ["Версия агента", worker.version || "—"], ["Каталог", worker.storage_path],
      ["Потоки", worker.threads ?? "По заданию"], ["Проверки / загрузки", (active.length - downloads.length) + " / " + downloads.length],
      ["RAM используется / всего", m.ram_total === undefined ? "—" : bytes(m.ram_total * m.ram_percent / 100) + " / " + bytes(m.ram_total)],
      ["Диск всего", bytes(m.disk_total)], ["Swap", bytes(m.swap_used)], ["Load average", num(m.load)], ["Ошибки за 10 мин", num(worker.errors)],
      ["Сеть, вход / выход", bytes(m.net_rx) + " / " + bytes(m.net_tx)], ["Диск, чтение / запись", bytes(m.disk_read) + " / " + bytes(m.disk_write)],
      ["Дескрипторы / соединения", num(m.open_files) + " / " + num(m.active_connections)], ["Агент работает", interval(m.uptime)]
    ]), table(["Операция", "Текущий ID", "Прогресс"], active.map((work) => work.kind === "scan" ?
      ["Проверка блока", work.next_id, "До " + work.range_end] :
      [work.payload.metadata.title, work.payload.video_id,
        (work.payload.metadata.delivery === "hls" ? bytes(work.downloaded_bytes) :
          bytes(work.downloaded_bytes) + " / " + bytes(work.payload.metadata.bytes)) + " · " +
        bytes(Math.round(work.downloaded_bytes / Math.max(1, (Date.now() - new Date(work.leased_at)) / 1000))) + "/с"]),
    "Активных операций нет")),
    el("div", { class: "actions" }, controls));
}

function auditTable(entries) {
  return panel("Последние действия", table(["Время", "Действие", "Результат", "Объект"], entries.map((entry) => [
    time(entry.time), entry.operation, entry.result, entry.job_id || entry.worker_id || "Сессия"
  ]), "История пуста"));
}

function field(title, name, placeholder = "", value = "", type = "text", settings = {}) {
  return el("label", {}, title, el("input", { name, placeholder, type, value, ...settings }));
}

function number(title, name, value, min, max) {
  return field(title, name, "", value, "number", { min, max });
}

function openDialog(title, body) {
  $("#dialog-title").textContent = title;
  $("#dialog-error").textContent = "";
  $("#dialog-body").replaceChildren(body);
  if (!$("#dialog").open) $("#dialog").showModal();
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

function jobForm(job = null) {
  const ownWorkers = state.workers.filter((worker) => worker.owned !== false || job?.worker_ids.includes(worker.id));
  if (!ownWorkers.length) {
    showFeedback("Добавьте ВМ в парк перед созданием задания");
    return;
  }
  const members = el("label", {}, "Рабочие ВМ", el("select", { name: "worker_ids", multiple: "", required: "" },
    ownWorkers.map((worker) => el("option", { value: worker.id,
      selected: job?.worker_ids.includes(worker.id) || !job && worker.enabled ? "" : null }, worker.name))));
  const common = [
    number("Потоки по умолчанию", "threads", job?.threads ?? 4, 1, 128),
    number("Проверки, запросов/с", "scan_rps", job?.scan_rps ?? 20, 1, 250),
    number("Загрузки, запросов/с", "download_rps", job?.download_rps ?? 8, 1, 250),
    number("Параллельные загрузки", "max_downloads", job?.max_downloads ?? 16, 1, 128)
  ];
  const form = el("form", {}, job ? null : field("Название", "name", "", "", "text", { required: "", maxlength: 80 }),
    job ? null : el("label", {}, "Режим", el("select", {name:"mode"},
      el("option", {value:"scan"}, "Только поиск"), el("option", {value:"download"}, "Поиск и скачивание"))),
    job ? null : field("Диапазон", "range", "[0,1000], A, [A,] или пусто"), members,
    el("div", { class: "fields" }, common),
    job ? null : el("details", {}, el("summary", {}, "Дополнительные параметры"), el("div", { class: "fields" },
      number("Размер блока", "block_size", 1000, 1, 10000), number("Тайм-аут, с", "timeout", 20, 1, 120),
      number("Повторные попытки", "retries", 4, 0, 10), number("Предел ID (необязательно)", "max_ids", "", 1, 9007199254740991),
      number("Предел времени, с", "max_seconds", "", 5, 2592000), number("Пропусков подряд", "stop_missing", "", 1, 1000000))),
    el("button", { class: "primary", type: "submit" }, job ? "Сохранить" : "Создать задание"));
  bindForm(form, "/jobs" + (job ? "/" + job.id : ""), job ? "PATCH" : "POST", (data) => {
    const values = { worker_ids: data.getAll("worker_ids") };
    if (!job) Object.assign(values, { name: data.get("name"), range: data.get("range"), mode: data.get("mode") });
    for (const [key, value] of data) if (value !== "" && !["name", "range", "worker_ids", "mode"].includes(key)) values[key] = Number(value);
    return values;
  }, job ? null : ({ id }) => navigate("jobs", id));
  openDialog(job ? "Настройки задания" : "Новое задание", form);
}

function workerForm(worker = null) {
  const auth = el("select", { name: "auth" }, el("option", { value: "password" }, "Пароль"), el("option", { value: "key" }, "Приватный SSH-ключ"));
  const secret = el("label");
  function credentialField() {
    secret.replaceChildren(auth.value === "password" ? "SSH-пароль" : "Приватный SSH-ключ",
      auth.value === "password" ? el("input", { name: "credential", type: "password", required: "", autocomplete: "new-password", maxlength: 1024 }) :
      el("textarea", { name: "credential", required: "", maxlength: 16384, spellcheck: "false" }));
  }
  auth.addEventListener("change", credentialField);
  credentialField();
  const fixedAddress = worker && !admin() ? { readonly: "" } : {};
  const form = el("form", {}, el("div", { class: "fields" },
    field("Имя ВМ", "name", "", worker?.name || "", "text", { required: "", maxlength: 80 }),
    field("IP-адрес", "host", "192.168.10.11", worker?.host || "", "text", { required: "", maxlength: 45, ...fixedAddress }),
    field("SSH-порт", "ssh_port", "", worker?.ssh_port ?? 22, "number", { min: 1, max: 65535, ...fixedAddress }),
    field("SSH-пользователь", "ssh_user", "operator", worker?.ssh_user || "", "text", { required: "", maxlength: 32 })),
    el("label", {}, "Открытый ключ SSH-сервера", el("input", { name: "host_key", required: "", maxlength: 1500, placeholder: "ssh-ed25519 AAAA…" }),
      el("small", {}, "Возьмите ключ из доверенной консоли ВМ.")),
    el("label", {}, "Вход по SSH", auth), secret,
    el("details", {}, el("summary", {}, "Ресурсы и каталог"), el("div", { class: "fields" },
      field("Каталог загрузок", "storage_path", "", worker?.storage_path || "/srv/kfarm"),
      number("Потоки (иначе по заданию)", "threads", worker?.threads || "", 1, 128),
      number("Лимит запросов/с", "request_rps", worker?.request_rps || 20, 1, 250),
      number("Резерв диска, ГиБ", "min_free_space_gb", worker ? Math.floor(worker.min_disk_bytes / 1024 ** 3) : 2, 0, 100000),
      number("Резерв RAM, МиБ", "min_ram_mb", worker ? Math.max(16, Math.floor(worker.min_ram_bytes / 1024 ** 2)) : 128, 16, 262144))),
    el("button", { type: "submit", class: "primary" }, worker ? "Обновить агент" : "Добавить ВМ"));
  bindForm(form, worker ? "/workers/" + worker.id + "/provision" : "/workers", "POST", (data) => {
    const values = Object.fromEntries(data);
    values.host_key = values.host_key.trim().split(/\s+/).slice(0, 2).join(" ");
    for (const [key, fallback] of Object.entries({ ssh_port: 22, threads: null, request_rps: 20, min_free_space_gb: 2, min_ram_mb: 128 })) {
      values[key] = values[key] === "" ? fallback : Number(values[key]);
    }
    return values;
  });
  openDialog(worker ? "Перенастроить ВМ" : "Добавить ВМ", form);
}

function workerSettings(worker) {
  const form = el("form", {}, number("Потоки (иначе по заданию)", "threads", worker.threads || "", 1, 128),
    number("Лимит запросов/с", "request_rps", worker.request_rps, 1, 250),
    el("button", { type: "submit", class: "primary" }, "Сохранить"));
  bindForm(form, "/workers/" + worker.id, "PATCH", (data) => ({
    threads: data.get("threads") ? Number(data.get("threads")) : null,
    request_rps: Number(data.get("request_rps") || worker.request_rps)
  }));
  openDialog("Параметры ВМ", form);
}

function videoAction(row) {
  if (!writable()) return null;
  const endpoint = "/jobs/" + row.job_id + "/videos/" + row.external_id;
  if (["download_queued", "retry_wait", "rate_limited", "downloading"].includes(row.status)) {
    const title = row.status === "downloading" ? "Отменить загрузку" : "Убрать из очереди";
    return button(title, () => mutate(endpoint + "/cancel"), "danger");
  }
  if (["found", "cancelled"].includes(row.status) && row.data.download_allowed &&
      ["completed", "running"].includes(row.state)) {
    return button("Скачать", () => mutate(endpoint + "/download"));
  }
  return null;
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

function workerChart(title, samples, max, format) {
  const section = el("section", {}, el("h3", {}, title));
  if (!samples.length) {
    section.append(el("p", {}, "Нет измерений"));
    return section;
  }
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 300 75");
  svg.setAttribute("class", "metric-chart");
  svg.setAttribute("aria-label", title);
  const line = document.createElementNS(svg.namespaceURI, "polyline");
  line.setAttribute("fill", "none");
  line.setAttribute("stroke", "currentColor");
  line.setAttribute("stroke-width", "2");
  line.setAttribute("points", samples.map((value, i) =>
    (i * 300 / Math.max(1, samples.length - 1)) + "," + (72 - 68 * Math.min(value / max, 1))).join(" "));
  svg.append(line);
  section.append(svg, el("p", {}, "Последнее: " + format(samples.at(-1))));
  return section;
}

async function workerHistory(worker) {
  try {
    const [health, rows] = await Promise.all([api("/workers/" + worker.id + "/health"),
                                         api("/workers/" + worker.id + "/metrics")]);
    const samples = rows.slice(0, 120).reverse();
    const series = key => samples.map(row => Number(row.data[key]) || 0);
    openDialog(worker.name, el("div", {},
      el("p", {}, (health.online ? "Heartbeat получен" : "Нет heartbeat") + " · " +
        (health.heartbeat_age_seconds == null ? "—" : Math.floor(health.heartbeat_age_seconds) + " с назад")),
      el("p", {}, worker.storage_path),
      workerChart("CPU, %", series("cpu"), 100, x => x.toFixed(1) + "%"),
      workerChart("RAM, %", series("ram_percent"), 100, x => x.toFixed(1) + "%"),
      workerChart("Свободно на файловой системе каталога", series("disk_free"),
                  Math.max(1, ...series("disk_total")), bytes)));
  } catch (error) {
    showFeedback(error.message);
  }
}

function fleet(workers) {
  const opened = new Set([...document.querySelectorAll("[data-worker-details][open]")].map((node) => node.dataset.workerDetails));
  return workers.length ? el("div", { class: "workers" }, workers.map((worker) => el("div", {},
    workerCard(worker, opened.has(worker.id)), button("Графики и состояние", () => workerHistory(worker))))) : null;
}

function videoCatalog(data) {
  const offset = state.videoOffset || 0;
  const page = (value) => { state.videoOffset = value; refresh(true); };
  return panel("Каталог", table(["ID", "Название", "Статус", "Хост хранения", "Размер", ""],
    data.map((row) => [row.external_id, row.data.title,
      row.status === "found" && row.data.download_allowed ? "Доступно для скачивания" : pill(row.status),
      row.host || (row.active_host ? "В работе: " + row.active_host : "—"),
      row.status === "downloading"
        ? ({video:"Видео", audio:"Звук", assembling:"Сборка", verifying:"Проверка"}[row.phase] || "Загрузка")
          + " · " + bytes(row.staged_bytes || 0) : bytes(row.bytes),
      el("div", {class: "actions"}, videoAction(row),
        writable() && !["download_queued", "downloading", "retry_wait", "rate_limited"].includes(row.status)
          ? button("Удалить из каталога", () => openDialog("Удалить видео из каталога?", el("div", {},
            el("p", {}, "Файл на диске и история задания сохранятся."),
            button("Удалить из каталога", () => {
              $("#dialog").close();
              mutate("/jobs/" + row.job_id + "/videos/" + row.external_id, "DELETE");
            }, "danger"))), "danger") : null)]), "Видео пока нет"), el("div", {class:"actions"},
    offset ? button("Назад", () => page(offset - 100)) : null,
    data.length === 100 ? button("Далее", () => page(offset + 100)) : null));
}

let generation = 0;
async function navigate(tab, job = null, owner = null) {
  state.tab = tab;
  state.job = job;
  state.owner = owner;
  state.videoOffset = 0;
  state.filter = "";
  state.after = "-1";
  state.eventFilter = {};
  showFeedback();
  await refresh(true);
}

async function refresh(force = false) {
  const focus = document.activeElement;
  if (!state.token || !force && ($("#dialog").open || ($("#view").contains(focus) &&
      focus.matches("input, select, textarea")))) return;
  const turn = ++generation;
  const { tab, job, owner } = state;
  try {
    const requests = [api("/workers" + (owner ? "?owner_id=" + owner.id : ""))];
    if (job) {
      const filter = new URLSearchParams({ status: state.filter, after: state.after });
      const logs = new URLSearchParams(Object.entries(state.eventFilter).filter(([, value]) => value)
        .map(([key, value]) => [key, ["since", "until"].includes(key) ? new Date(value).toISOString() : value]));
      requests.push(api("/jobs/" + job), api("/jobs/" + job + "/items?" + filter), api("/jobs/" + job + "/events?" + logs));
    } else if (tab === "audit") requests.push(api("/audit"));
    else if (tab === "videos") requests.push(api("/videos?offset=" + (state.videoOffset || 0)));
    else if (tab === "users") {
      requests.push(owner ? Promise.resolve(owner) : api("/users"));
      if (owner) requests.push(api("/videos?owner_id=" + owner.id + "&offset=" + (state.videoOffset || 0)));
    } else if (tab !== "workers") requests.push(api("/jobs"));
    const [workers, data, results, logs] = await Promise.all(requests);
    if (turn !== generation || !state.token) return;
    state.workers = workers;
    const [title, description] = captions[tab];
    $("#page-title").textContent = job ? data.name : owner?.username || title;
    $("#breadcrumb").textContent = job ? "Личный кабинет / Задания" : "Личный кабинет / " + title;
    $("#page-description").textContent = job ? "Диапазон " + range(data) + (data.source === "kinescope" ? " · Kinescope" : "") : owner ? roles[owner.role] : description;
    const live = $("#connection");
    live.classList.remove("off");
    live.lastChild.textContent = "Данные актуальны";
    document.querySelectorAll("[data-tab]").forEach((node) => {
      if (node.dataset.tab === tab) node.setAttribute("aria-current", "page");
      else node.removeAttribute("aria-current");
    });
    const active = document.activeElement;
    const focusArea = !force && $("#actions").contains(active) ? $("#actions") :
      !force && $("#view").contains(active) ? $("#view") : null;
    const focusItems = "button, input, select, summary";
    const focusIndex = focusArea ? [...focusArea.querySelectorAll(focusItems)].indexOf(active) : -1;
    $("#actions").replaceChildren();
    let content;
    if (job) {
      content = jobDetail(data, results, logs);
    } else if (tab === "overview" || tab === "jobs") {
      if (writable()) $("#actions").append(button("+ Новое задание", () => jobForm(), "primary"));
      content = tab === "overview" ? dashboard(data) : panel("Все задания", jobsTable(data));
    } else if (tab === "workers") {
      if (writable()) $("#actions").append(button("+ Добавить ВМ", () => workerForm(), "primary"));
      content = fleet(workers) || panel("Ваш парк", blank("Подключите первую виртуальную машину"));
    } else if (tab === "videos") {
      content = videoCatalog(data);
    } else if (tab === "users") {
      if (owner) {
        $("#actions").append(button("К пользователям", () => navigate("users")));
        content = [panel("Хосты", fleet(workers) || blank("У пользователя пока нет ВМ")), videoCatalog(results)];
      } else {
        content = panel("Аккаунты", table(["Пользователь", "Роль", ""], data.map((person) =>
          [person.username, roles[person.role], button("Открыть карточку", () => navigate("users", null, person))])),
          "Пользователей пока нет");
      }
    } else content = auditTable(data);
    $("#view").replaceChildren(...[content].flat());
    if (focusIndex >= 0) focusArea.querySelectorAll(focusItems)[focusIndex]?.focus({ preventScroll: true });
  } catch (error) {
    if (turn !== generation) return;
    const live = $("#connection");
    live.classList.add("off");
    live.lastChild.textContent = "Нет обновлений";
    if (force) showFeedback(error.message);
  }
}
setInterval(() => refresh(), 4000);
