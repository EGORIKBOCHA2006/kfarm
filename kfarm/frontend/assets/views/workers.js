import {
  button, bytes, definitions, el, eventTable, field, interval, num, number, openDialog,
  pill, showFeedback, table, time,
} from "../shared/ui.js";

export function createWorkerViews({ api, mutate, writable, admin, bindForm }) {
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

  return { fleet, workerForm };
}

export function workerStatus(worker) {
  if (worker.provision_state === "configuring") return "configuring";
  if (worker.provision_state === "failed") return "install_failed";
  if (worker.provision_state === "configured" && !worker.heartbeat) return "awaiting_heartbeat";
  return worker.online ? "online" : "offline";
}
