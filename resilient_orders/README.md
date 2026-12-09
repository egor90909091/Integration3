# Сервис заявок с защитой от ненадёжного склада

Практическая работа № 3.

Сервис реализует две операции:

1. `GET /api/v1/parts/{sku}/availability?quantity=N` — проверка наличия запчастей.
   Сервис обращается к внешнему складу по контракту
   `GET /v1/parts/{sku}/availability?quantity=N` и отвечает, хватает ли запчастей.
2. `GET /api/v1/orders/{number}` — просмотр заявки по номеру. Данные лежат в памяти,
   обращений к складу нет, поэтому операция доступна, пока склад отвечает медленно.

## Стек

Python 3.13, FastAPI, httpx (`AsyncClient`), pydantic-settings.
Запуск — uvicorn, инфраструктура — docker-compose.

## Структура

| Файл | Роль |
|---|---|
| `common.py` | настройки из env, доменные модели, причины деградации |
| `resilience.py` | бюджет времени (Deadline), Circuit Breaker, Bulkhead |
| `warehouse.py` | единственное место обращений к складу: контракт, таймауты, повторы |
| `orders.py` | заявка 427 в памяти |
| `app.py` | HTTP-интерфейс, health, обработка ошибок |
| `warehouse_stub.py` | заглушка склада для локального запуска (не входит в решение) |

## Запуск локально

Команды выполняются из корня проекта (`Integration3`), venv лежит там же.

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r resilient_orders/requirements.txt

# терминал 1 — заглушка склада
.venv/bin/uvicorn warehouse_stub:app --app-dir resilient_orders --port 8081

# терминал 2 — сервис заявок
WAREHOUSE_BASE_URL=http://localhost:8081 \
  .venv/bin/uvicorn app:app --app-dir resilient_orders --port 8080
```

Swagger: http://localhost:8080/docs

## Запуск в Docker

```bash
docker compose up --build
```

Сервис заявок — http://localhost:8080, заглушка склада — http://localhost:8081.
Сервис склада не пишется: в compose поднимается только заглушка для проверки.

## Быстрая проверка

```bash
# заявка и наличие
curl -s "http://localhost:8080/api/v1/orders/427"
curl -s "http://localhost:8080/api/v1/parts/P-42/availability?quantity=3"

# склад тормозит: наличие — unknown/timeout, заявка по-прежнему доступна
curl -s -X POST "http://localhost:8081/__admin/mode/slow?delay=3"
curl -s "http://localhost:8080/api/v1/parts/P-42/availability?quantity=3"
curl -s "http://localhost:8080/api/v1/orders/427"
curl -s -X POST "http://localhost:8081/__admin/reset"
```

Полный разбор сценариев — в отчёте.

## Параметры

Все значения задаются через env (см. `.env.example`).

| Параметр | По умолчанию | Смысл |
|---|---|---|
| `WAREHOUSE_BASE_URL` | `http://localhost:8081` | адрес склада |
| `WAREHOUSE_CONNECT_TIMEOUT` | 0.3 с | таймаут соединения |
| `WAREHOUSE_READ_TIMEOUT` | 0.8 с | таймаут чтения ответа |
| `AVAILABILITY_BUDGET` | 2.5 с | сколько пользователь ждёт всего |
| `AVAILABILITY_ATTEMPTS` | 2 | попыток на запрос |
| `RETRY_BACKOFF` | 0.1 с | базовая пауза перед повтором (+ jitter) |
| `BREAKER_WINDOW` | 20 | размер окна исходов |
| `BREAKER_MIN_CALLS` | 5 | минимум вызовов для оценки |
| `BREAKER_RATIO` | 0.5 | доля ошибок для размыкания |
| `BREAKER_OPEN_SECONDS` | 10 с | пауза в Open |
| `WAREHOUSE_MAX_CONCURRENCY` | 10 | слотов Bulkhead |

## Как это работает

- **Timeout + бюджет.** На попытку `httpx.Timeout`, на весь запрос `asyncio.timeout`.
  Повтор не стартует, если до дедлайна не хватает времени на попытку.
- **Retry.** Только для `503`/`5xx`/таймаутов/обрыва связи. `400` и `404` не повторяются.
- **Circuit Breaker.** Ошибки копятся в окне; при достижении порога цепь размыкается,
  half-open пропускает ровно один пробный вызов.
- **Bulkhead.** Не больше 10 одновременных вызовов склада; ожидание слота ограничено.
- **Деградация.** Если наличие выяснить не удалось, пользователь получает `status=unknown`
  с причиной, а не ложное `available=false`.
- **Изоляция.** Просмотр заявки — чтение словаря без `await` и I/O, поэтому медленный
  склад не блокирует диспетчера.
- `GET availability` идемпотентен, поэтому повтор безопасен; для резервирования
  понадобился бы ключ идемпотентности.
