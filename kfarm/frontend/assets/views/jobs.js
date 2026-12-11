import {
  $, bar, button, bytes, definitions, el, eventTable, field, interval, labels,
  metric, num, number, openDialog, panel, pill, showFeedback, table,
} from "../shared/ui.js";
import { workerStatus } from "./workers.js";

export function createJobViews({ api, state, navigate, refresh, mutate, writable, bindForm }) {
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

  return { dashboard, jobsTable, jobDetail, jobForm };
}

export function range(job) {
  return "[" + job.range_start + ", " + (job.range_end ?? "") + "]";
}
