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

## Что не покрыто

- Сквозная проверка через настоящий RabbitMQ в CI не добавлена: relay проверен юнит-тестами с подменой брокера, outbox и inbox проверены на PostgreSQL.
- Потребитель TaskCreated в Audit остаётся на естественном ключе: `audit_id = task-{task_id}` уникален, параллельный повтор получает уже созданный аудит (AL-8, `docs/CRAWL.md`).
- HITLApproved продолжает идти через собственный outbox Management (`hitl_history`); на общий пока не переведён.
- Права DML runtime-роли на `public.event_outbox` миграция не выдаёт (как и для других таблиц схемы `public`). Выдать при настройке ролей.
- Прямые публикации Арсения переводятся на `publish_event()` отдельно.

## Проверка

Юнит: `test_event_envelope.py`, `test_event_relay.py`, `test_event_inbox.py`, `test_*_event_outbox_producer.py`. PostgreSQL: `tests/integration/test_event_outbox_postgres.py` (атомарность, откат, дубли, аренда и перехват, параллельные relay и доставки, миграция вверх и вниз).
