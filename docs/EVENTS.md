# События между сервисами: envelope, outbox, inbox (AL-11, ТЗ §15.1)

## Что гарантируется

События `TaskCreated`, `CrawlCompleted` и `FFScoreRecalculated` пишутся в таблицу `public.event_outbox` **в той же транзакции**, что и бизнес-запись (задача, итог аудита, балл). Если транзакция откатилась, события нет. Если она зафиксирована, событие не потеряется, даже когда сервис упал до отправки. Отправляет его relay.

Доставка at-least-once: один и тот же `event_id` может прийти дважды. Потребитель отбрасывает повтор через inbox, поэтому бизнес-эффект выполняется один раз.

## Конверт (`services/event_envelope.py`)

Поля: `event_id` (UUID), `event_type`, `event_version`, `aggregate_id`, `aggregate_version`, `project_id`, `occurred_at` (с часовым поясом), `correlation_id`, `causation_id`, `payload_schema`, `payload`. Для читателей прежнего формата дублируются `event_name` и `produced_at`.

| Событие | Версия | Routing key | Агрегат |
| --- | --- | --- | --- |
| TaskCreated | 1 | `management.task.created` | task_id |
| CrawlCompleted | 1 | `audit.crawl.completed` | audit_id |
| FFScoreRecalculated | 2 | `semantic.ffscore.recalculated` | ff_score_id |

Конверт без `event_version` (сообщения, уже лежащие в очереди при выкладке) читается как `legacy` и не отвергается. В outbox legacy-формат не принимается. NaN и Infinity в payload запрещены, размер конверта не больше 8 МиБ.

## Outbox (`services/event_outbox.py`)

- Производитель вызывает `publish_event(session, producer, EnvelopeDraft(...))` внутри своей транзакции и сам делает commit. Модуль ничего не коммитит.
- Уникальность `(event_type, aggregate_id, aggregate_version)`: повтор той же операции не создаёт второе сообщение.
- Конверт, маршрут и тип неизменяемы (триггер); меняются только поля доставки.
- Статусы: `pending` → `leased` → `published`. Relay берёт строку в аренду на 30–300 с (`FOR UPDATE SKIP LOCKED`), аренда упавшего relay перехватывается.
- Ошибка отправки возвращает строку в `pending` с экспоненциальной паузой (максимум 300 с) и кодом `publisher_unavailable`, `publisher_timeout` или `publisher_rejected`. Повтор отправляет тот же конверт.

## Relay (`services/event_relay.py`)

Работает фоновой задачей внутри Audit, Management и Semantic. Отправка идёт с publisher confirms и `mandatory=True`: событие считается отправленным, только если брокер подтвердил и нашёл маршрут. Недоступность брокера или БД relay не останавливает, он ждёт и пробует снова.

Если `RABBITMQ_URL` не задан, relay не запускается, события остаются в `pending` и уйдут после настройки брокера.

## Inbox (`services/event_inbox.py`)

Потребитель сначала вставляет строку в `public.processed_events` (`INSERT ... ON CONFLICT DO NOTHING`), и только вставивший выполняет эффект. Строка inbox и эффект фиксируются одной транзакцией, поэтому откат отменяет оба. Параллельная доставка того же события ждёт коммита первой, потом видит конфликт и пропускает эффект. Сообщение подтверждается брокеру (`ack`) после commit. Повторы, DLQ и circuit breaker остаются в `services/event_resilience.py`.

Потребители: Semantic (TaskCreated, CrawlCompleted), Management (CrawlCompleted, FFScoreRecalculated), Reporting (FFScoreRecalculated). Анализ в Semantic получает детерминированный id `analysis-{event_id}`, поэтому повтор не создаёт второй анализ. Management отбрасывает FFScoreRecalculated старше уже записанного (по `occurred_at`).

## Повторы, DLQ, breaker и наблюдаемость (AL-16, ТЗ §15.1–15.3)

**Повторы и DLQ** (`services/event_resilience.py`). Первая обработка и до трёх повторов через 10, 60 и 300 секунд. Потребитель не ждёт: сообщение уходит в очередь `{queue}.retry.{N}s` с TTL, по истечении возвращается в основную очередь. После третьего повтора сообщение отклоняется в `{queue}.dlq`. Номер попытки хранится в `failed_events.attempt`; если БД недоступна, берётся заголовок `x-retry-attempt`, чтобы повтор не потерялся. Если сбой БД — это сбой обработки, а не сообщения, событие повторяется, а не уходит сразу в DLQ.

**Breaker** (`services/event_breaker.py`, `services/event_guard.py`). Открывается, когда в скользящем окне 300 секунд доля ошибок больше 50% при минимум 10 вызовах. Через 30 секунд переходит в half-open и пропускает 10 пробных вызовов: он снова открывается, как только доля ошибок среди пробных достигает 10%, и закрывается, если все пробные прошли; окно при закрытии очищается. Состояние лежит в Redis и общее для реплик; при сбое Redis работает копия в памяти процесса (метрика `event_breaker_store_degraded_total`). Пока breaker открыт, событие не обрабатывается и не уходит в DLQ: оно откладывается в очередь повтора **без расхода попытки**. Невалидные сообщения в окне не учитываются: они не говорят о состоянии зависимостей, а сразу закрываются в DLQ.

**Redis-буфер** временный: копия неудачного события на 10 минут (`EVENT_BUFFER_TTL_SECONDS`), не больше 1000 записей на потребителя. Единственной копией он не бывает: событие есть в очереди повтора или DLQ и в `failed_events`.

**Маскирование** (`services/event_redaction.py`). Ошибка, заголовки, тело сообщения и payload проходят через маскирование до записи в `failed_events` и в буфер: значения под ключами вроде `password`, `token`, `api_key`, `authorization`, `secret` и подобные, а также токены и пароли внутри текстов. При изменении в `metadata.redacted` ставится `true`. Ключи ищутся по словам, поэтому `passed` или `shipping` не маскируются.

**Replay** (`services/event_replay.py`). Только роли `owner` и `admin`. Событие публикуется в основной exchange с тем же `event_id`, дубль отсекает inbox. Каждая попытка, в том числе отказ, дописывается в `failed_events.metadata.replay_audit` (журнал только растёт). Событие с замаскированным payload не воспроизводится: исходных данных в таблице нет. Схема БД не менялась.

**Метрики** (`services/event_metrics.py`, `GET /metrics/events` в Audit, Semantic и Reporting): `event_processed_total`, `event_retry_total`, `event_dlq_total`, `event_processing_seconds`, `event_latency_seconds` (p50/p95/p99 считаются по корзинам), `event_breaker_state`, `event_queue_depth`, `event_consumer_up`, `event_alerts_total` и другие. Отдельная библиотека не подключалась: она требует правки lock-файлов всех сервисов.

**Состояние и алерты** (`services/event_health.py`, `services/event_alerts.py`). `GET /health/events` отдаёт `live`, `ready` и `degraded` и состояние каждого потребителя. Статус `unavailable` (код 503): потребитель не подключён или молчит дольше `EVENT_ALERT_HEARTBEAT_STALE_SECONDS`. Статус `degraded` (код 200): потребители работают, но breaker открыт. Heartbeat шлёт фоновая задача supervisor, поэтому он ловит остановку потребителя, но не зависание обработки одного сообщения. Supervisor переподключает потребителя с паузами 1, 2, 5, 10, 30 секунд. Правила алертов: открытый breaker, рост DLQ, устаревший heartbeat, отключённый потребитель, очередь длиннее `EVENT_ALERT_QUEUE_DEPTH`. Один алерт не чаще раза в `EVENT_ALERT_COOLDOWN_SECONDS`; доставка в `EVENT_ALERT_WEBHOOK_URL` (http/https), без URL алерт пишется в лог. Недоставленный алерт отправляется при следующей проверке.

**Настройки** читаются из переменных окружения (`services/event_settings.py`, лежит в `services/`, потому что образы Semantic и Reporting не копируют `config/`): `EVENT_BREAKER_WINDOW_SECONDS`, `_MIN_CALLS`, `_OPEN_RATIO`, `_CLOSE_RATIO`, `_COOLDOWN_SECONDS`, `_PROBE_CALLS`; `EVENT_BUFFER_TTL_SECONDS`, `_MAX_ITEMS`; `EVENT_ALERT_*`. Некорректное значение (не число, вне допустимых границ) останавливает запуск с понятной ошибкой, а не подменяется молча.

## Что не покрыто

- Сквозная проверка через настоящий RabbitMQ в CI не добавлена: relay проверен юнит-тестами с подменой брокера, outbox и inbox проверены на PostgreSQL.
- Потребитель TaskCreated в Audit остаётся на естественном ключе: `audit_id = task-{task_id}` уникален, параллельный повтор получает уже созданный аудит (AL-8, `docs/CRAWL.md`).
- HITLApproved продолжает идти через собственный outbox Management (`hitl_history`); на общий пока не переведён.
- Права DML runtime-роли на `public.event_outbox` миграция не выдаёт (как и для других таблиц схемы `public`). Выдать при настройке ролей.
- Прямые публикации Арсения переводятся на `publish_event()` отдельно.
- AL-16: потребители Management (`services/management_service/events/`) не переписывались, они получают повторы, breaker и маскирование через общие модули, но без supervisor, `/health/events` и `/metrics/events`.
- AL-16: replay оформлен как функция `replay_failed_event`; HTTP-маршрута для неё пока нет (нужна проверка роли в gateway).
- AL-16: алерты по `outcome_unknown` и устаревшим источникам данных не подключены; метрики очереди outbox (число и возраст неотправленных событий) не публикуются.
- AL-16: проверки настоящего RabbitMQ нет: путь через очереди повтора проверен подменой брокера.
- Тесты на PostgreSQL и Redis (`tests/integration/`) в `ci.yml` не подключены.

## Проверка

Юнит: `test_event_envelope.py`, `test_event_relay.py`, `test_event_inbox.py`, `test_*_event_outbox_producer.py`. PostgreSQL: `tests/integration/test_event_outbox_postgres.py` (атомарность, откат, дубли, аренда и перехват, параллельные relay и доставки, миграция вверх и вниз).

AL-16. Юнит: `test_event_breaker.py`, `test_event_redaction.py`, `test_event_resilience.py`, `test_event_replay.py`, `test_event_health_alerts.py`. Интеграция: `tests/integration/test_event_failures_postgres.py` (маскирование, номера попыток, replay и журнал на PostgreSQL; `TEST_PG_ADMIN_URL`), `test_event_breaker_redis.py` (общее окно реплик, half-open; `TEST_REDIS_URL`), `test_event_alerts_webhook.py` (настоящий HTTP на loopback).
