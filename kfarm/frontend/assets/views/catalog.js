import { $, button, bytes, el, openDialog, panel, pill, table } from "../shared/ui.js";

export function createCatalogView({ state, refresh, mutate, writable }) {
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

  function playback(row) {
    const id = row.data.provider_video_id;
    if (typeof id !== "string" || !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id)) return null;
    const url = "https://kinescope.io/embed/" + id;
    return button("Смотреть", () => openDialog(row.data.title, el("div", {},
      el("iframe", { class: "video-player", src: url, title: row.data.title,
        allow: "fullscreen; picture-in-picture; encrypted-media", allowfullscreen: "" }),
      el("a", { href: "https://kinescope.io/" + id, target: "_blank", rel: "noopener noreferrer" }, "Открыть в Kinescope")
    )));
  }

  function videoCatalog(data) {
    const offset = state.videoOffset || 0;
    const page = (value) => { state.videoOffset = value; refresh(true); };
    return panel("Каталог", table(["ID", "Название", "Статус", "Хост хранения", "Размер", ""],
      data.map((row) => [row.external_id, row.data.title,
        row.status === "found"
          ? (row.data.download_allowed ? "Доступно для скачивания" : "Найдено, скачивание недоступно") : pill(row.status),
        row.host || (row.active_host ? "В работе: " + row.active_host : "—"),
        row.status === "downloading"
          ? ({video:"Видео", audio:"Звук", assembling:"Сборка", verifying:"Проверка"}[row.phase] || "Загрузка")
            + " · " + bytes(row.staged_bytes || 0) : bytes(row.bytes),
        el("div", {class: "actions"}, playback(row), videoAction(row),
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

  return { videoCatalog };
}
