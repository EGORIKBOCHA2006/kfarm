# HTTP API

JSON, HTTPS в рабочем развёртывании. Для пользователя и агента используются отдельные bearer-токены, передаваемые в заголовке `Authorization`. Никогда не передавайте токены как параметры URL. При повреждённых входных данных ответ содержит краткое поле `detail`.

| Метод и путь | Доступ и действие |
| --- | --- |
| `POST /api/login` | `username`, `password`. Возвращает `token`, `username`, `role`. Срок сессии 8 ч. |
| `GET /api/me`, `POST /api/logout` | Текущая сессия или её завершение. |
| `GET /api/jobs`, `GET /api/jobs/{job_id}` | Задания аккаунта и сводка. У списка есть `offset`, по 50 записей. |
| `POST /api/jobs` | Оператор. `name`, `range`, `worker_ids`. Дополнительно `block_size`, `threads`, `timeout`, `retries`, `scan_rps`, `download_rps`, `max_downloads`, `max_ids`, `stop_missing`, `max_seconds`. |
| `PATCH /api/jobs/{job_id}` | Оператор. Изменяет список ВМ, число потоков или лимиты скорости. |
| `POST /api/jobs/{job_id}/{action}` | Оператор. `start`, `pause`, `resume`, `stop`, `retry-errors`. |
| `GET /api/jobs/{job_id}/items` | Фильтры `status`, курсор `after`. До 100 результатов, ID в JSON представлены строками. |
| `GET /api/jobs/{job_id}/export` | CSV, до 10 000 результатов с теми же фильтром и курсором. |
| `GET /api/jobs/{job_id}/events` | Фильтры `worker_id`, `external_id`, `status`, `since`, `until`. Время в ISO 8601 с часовым поясом. |
| `GET /api/workers`, `GET /api/workers/{worker_id}` | ВМ владельца, состояние агентской связи, метрики, аренды и предупреждения. |
| `POST /api/workers` | Администратор. `name`, `host`, `ssh_user`, `host_key`, `auth` (`password` или `key`) и `credential`. Дополнительно `ssh_port`, путь и пороги ресурсов. Возвращает ID ВМ и 202. |
| `POST /api/workers/{worker_id}/provision` | Администратор. Те же параметры. Обновляет адрес при необходимости и меняет токен агента. |
| `PATCH /api/workers/{worker_id}` | Оператор. `enabled`, `threads`, `request_rps`. Значение `threads: null` включает глобальное значение задания. |
| `GET /api/workers/{worker_id}/metrics`, `GET /api/workers/{worker_id}/events` | Метрики и события выбранной ВМ. |
| `GET /api/audit` | Последние действия текущего аккаунта. |

Во всех агентских запросах используется один токен, выданный для указанной ВМ.

| Метод и путь | Протокол агента |
| --- | --- |
| `POST /api/workers/register?worker_id=...` | Регистрация агента с версией и метриками. Возвращает интервал heartbeat, срок аренды и пороги ВМ. |
| `POST /api/workers/{worker_id}/heartbeat` | Метрики и продление действующих аренд. Возвращает список действующих пар `ticket_id`, `epoch`. |
| `POST /api/workers/{worker_id}/lease` | Получить блок или загрузку. 204 означает, что подходящей работы сейчас нет. |
| `POST /api/workers/{worker_id}/permit` | Разрешение на следующий HTTP-запрос. При `wait > 0` агент ждёт и запрашивает разрешение заново. |
| `POST /api/workers/{worker_id}/progress` | Результат проверки записи с полями `ticket_id`, `epoch`, `external_id`, `status`, `http_status`, `duration_ms`. Для `found` передаются разрешённые метаданные. |
| `POST /api/workers/{worker_id}/file-progress` | Передать текущий размер частичного файла в байтах. |
| `POST /api/workers/{worker_id}/complete` | Передать размер завершённого файла и SHA-256. Локальный путь строит координатор. |
| `POST /api/workers/{worker_id}/fail` | Ошибка загрузки. `disk` и `memory` переводят билет в начало очереди. |

Протокол версии 2 добавляет два метода. При аренде поле `source` показывает, какой источник настроен для задания.

| Метод и путь | Действие |
| --- | --- |
| `POST /api/workers/{worker_id}/kinescope/check` | `ticket_id`, `epoch`, `external_id`. Координатор проверяет текущий ID через API Kinescope и сохраняет результат. При `wait > 0` агент повторяет запрос после ожидания. |
| `POST /api/workers/{worker_id}/kinescope/link` | `ticket_id`, `epoch`. Для действующей аренды координатор повторно получает разрешённый файл и возвращает временную ссылку агенту. Задачи `delivery: file` проверяются по размеру и MD5 источника. Для `delivery: hls` агенты версии 3 проверяют сегменты, собирают и проверяют MP4, затем передают фактический размер и SHA-256 в `complete`. |

Основные коды ошибок — 401 для отсутствующего или истёкшего токена, 403 для недостаточной роли, 404 для отсутствующего объекта аккаунта, 409 для устаревшей аренды или недопустимого перехода, 422 для ошибки ввода, 503 для временной недоступности БД.

Для отдельного видео оператор может вызвать `POST /api/jobs/{job_id}/videos/{id}/cancel`. Метод отменяет ожидающую загрузку, повтор или действующую аренду. Агент прекращает работу после отзыва аренды. Уже подтверждённый файл сохраняется. Повторный `POST /api/jobs/{job_id}/videos/{id}/download` ставит отменённую загрузку обратно в очередь.
