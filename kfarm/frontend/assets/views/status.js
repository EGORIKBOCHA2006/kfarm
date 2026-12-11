import { definitions, panel, pill } from "../shared/ui.js";

export function connectionPanel(status) {
  const sources = {
    public: "Настроен: публичные страницы",
    project: "Настроен: API проекта",
  };
  return panel("Подключения", definitions([
    ["Координатор", pill(status.coordinator ? "online" : "offline")],
    ["PostgreSQL", pill(status.database ? "online" : "offline")],
    ["RabbitMQ", pill(status.broker ? "online" : "offline")],
    ["Kinescope", sources[status.kinescope] || "Не настроен для аккаунта"],
    ["Установка агентов по SSH", status.worker_enrollment ? "Доступна" : "Требуется сетевой адрес и разрешённые ВМ"],
  ]));
}
