export const $ = (selector) => document.querySelector(selector);

export const labels = {
  created: "Создано", validating: "Проверка", running: "В работе", pausing: "Пауза после блока", paused: "На паузе",
  stopped: "Остановлено", completed: "Завершено", failed: "Ошибка", online: "В сети", offline: "Нет связи",
  configuring: "Установка агента", install_failed: "Ошибка установки", awaiting_heartbeat: "Ожидает heartbeat", not_found: "Не найдено", forbidden: "Доступ закрыт", found: "Найдено",
  skipped: "Пропущено", download_queued: "В очереди", downloading: "Загружается", rate_limited: "Лимит запросов",
  retry_wait: "Ожидает повтора", pending: "Ожидает", checking: "Проверяется", cancelled: "Отменено"
};
const tones = {
  running: "good", completed: "good", online: "good", failed: "bad", offline: "bad", forbidden: "bad",
  awaiting_heartbeat: "warn", install_failed: "bad", paused: "warn", pausing: "warn", configuring: "warn", rate_limited: "warn"
};

export function el(tag, attrs = {}, ...children) {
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

export function button(text, handler, className = "") {
  return el("button", { type: "button", class: className, onclick: handler }, text);
}

export function showFeedback(text = "", success = false) {
  $("#feedback").textContent = text;
  $("#feedback").classList.toggle("success", success);
}

export const num = (value) => value === null || value === undefined ? "—" : new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(value);
export const bytes = (value) => {
  if (value === null || value === undefined) return "—";
  if (value === 0) return "0 Б";
  const step = Math.min(4, Math.max(0, Math.floor(Math.log(value) / Math.log(1024))));
  return num(value / 1024 ** step) + " " + ["Б", "КиБ", "МиБ", "ГиБ", "ТиБ"][step];
};
export const time = (value) => value ? new Date(value).toLocaleString("ru-RU") : "—";
export const interval = (value) => value === null || value === undefined ? "—" : value < 60 ? num(value) + " с" : num(Math.round(value / 60)) + " мин";
export const pill = (value) => el("span", { class: "pill " + (tones[value] || "") }, labels[value] || value);

export function metric(label, value) {
  return el("div", { class: "metric" }, el("small", {}, label), el("strong", {}, value));
}

export function definitions(rows) {
  return el("dl", {}, rows.flatMap(([label, value]) => [el("dt", {}, label), el("dd", {}, value)]));
}

export function panel(title, body, controls = null) {
  return el("section", { class: "panel" }, el("div", { class: "panel-head" }, el("h2", {}, title), controls), body);
}

export function blank(text) {
  return el("div", { class: "blank" }, text);
}

export function table(columns, rows, empty) {
  if (!rows.length) return blank(empty);
  return el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, columns.map((column) => el("th", { scope: "col" }, column)))),
    el("tbody", {}, rows.map((row) => el("tr", {}, row.map((value) => el("td", {}, value)))))));
}

export function bar(value) {
  if (value === null) return "Открытый";
  return el("div", { class: "progress" }, el("progress", { value, max: 100, "aria-label": "Прогресс" }), num(value) + "%");
}

export function eventTable(rows) {
  return table(["Время", "Операция", "Результат", "ID видео", "Код", "Компонент"], rows.map((event) => [
    time(event.time), event.operation, labels[event.result] || event.result, event.external_id ?? "—",
    event.code || "—", event.component
  ]), "Событий пока нет");
}

export function field(title, name, placeholder = "", value = "", type = "text", settings = {}) {
  return el("label", {}, title, el("input", { name, placeholder, type, value, ...settings }));
}

export function number(title, name, value, min, max) {
  return field(title, name, "", value, "number", { min, max });
}

export function openDialog(title, body) {
  $("#dialog-title").textContent = title;
  $("#dialog-error").textContent = "";
  $("#dialog-body").replaceChildren(body);
  if (!$("#dialog").open) $("#dialog").showModal();
}
