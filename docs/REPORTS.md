# Отчёты weekly и monthly (AL-15)

Отчёты версии `report_schema_v1` собирает `services/reporting_service/`. Требования: ТЗ §14.1–14.3, AC-11, DEC-05. Изменение колонок, правил CSV или формул требует новой версии схемы; старые отчёты остаются в своей версии.

## Что это и как работает

`POST /reporting/reports` с `report_type` `weekly` или `monthly` читает подключённые источники (GSC, GA4, Яндекс Вебмастер) или принимает пример данных, сохраняет всё в `reports.data` и считает по нему CSV-файлы и манифест. Файлы собирает чистая функция (`report_builders/compose.py`) только из сохранённых данных: времени, сети и базы в ней нет. Поэтому один и тот же сохранённый набор и одна версия генератора дают одинаковые байты и порядок строк. Время генерации записано только в манифесте и в файлы не входит. `GET /reporting/reports/{id}/manifest` пересобирает файлы и сравнивает хеши (`verification.reproducible`).

Типы `raw` и `changelog` работают по-старому: схемы v1 у них нет.

## Периоды

Часовой пояс UTC. Период включает начало `period_start` и заканчивается до 00:00 дня после `period_end`. Weekly это ISO-неделя (понедельник–воскресенье), monthly это календарный месяц целиком. Без дат берётся последняя завершённая неделя или месяц на `as_of` (по умолчанию сегодня в UTC). Невыровненный или незавершённый период отклоняется до чтения источников: `period_not_aligned_weekly`, `period_not_aligned_monthly`, `period_not_complete`, `period_requires_both_dates`.

## Файлы и колонки

`report.csv` всегда, `journal.csv` только если передан журнал и его снимок. Правила CSV записаны в манифесте: UTF-8 без BOM, разделитель `,`, все ячейки в кавычках, строки CRLF, десятичная точка без экспоненты и разделителей тысяч (до 6 знаков, лишние нули убраны). Пустое значение это `null`: рядом `status = unavailable` и `reason`. `measured` с нулём это измеренный ноль. Текст с началом `=`, `+`, `-`, `@` (в том числе полноширинные варианты, табуляция и BOM) получает префикс `'`; обычные отрицательные числа остаются числами.

Колонки `report.csv` (порядок фиксирован): `schema_version, report_type, period_start, period_end, data_mode, section, metric, dimension, value, unit, status, reason, numerator, denominator, coverage, formula_version, source, source_snapshot_id, source_captured_at`. Типы записаны в манифесте (`columns.report`) и в `schemas/schema_v1.py`. Колонки `journal.csv`: см. `JOURNAL_COLUMNS` в том же файле. Журнал содержит только перечисленные колонки (секреты, заголовки, сырой HTML и лишние поля в файл не попадают), длинный текст обрезается до 300 символов.

## Состав отчётов

**Weekly**: `search` (итоги свойства GSC и метрики по группам запросов), `core_web_vitals`, `crawl`, `tasks`, `hitl`, `journal`.
**Monthly**: `score` (FF-Score и E-E-A-T с версией формулы и происхождением), `traffic`, `economics`, `hitl`, `journal`.

- **Группы запросов** задаются явно в `inputs.query_groups` (`name`, `terms`, `match` = `contains` или `exact`). Запрос попадает в первую подходящую группу по порядку, остальное в `__ungrouped__`. Без групп метрика недоступна (`query_groups_not_defined`). CTR группы это сумма кликов к сумме показов, позиция взвешена показами (`position_weighted_by_impressions_v1`), строки без позиции в вес не входят, группа без строк это `unavailable`, а не 0. Строки запросов у GSC это ограниченная детализация: `coverage` показывает долю показов свойства, которую они покрывают.
- **CWV Good share** = good / (good + needs_improvement + poor), в колонках числитель и знаменатель. `coverage` = измеренные страницы / все страницы, страницы без данных (`unknown`) отдельной строкой и в долю не входят.
- **Трафик GA4** помечен `_all_channels`: коннектор не фильтрует канал. `organic_sessions` всегда `unavailable` с причиной `organic_channel_filter_not_applied`.
- **Журнал**: проекция единого журнала операций. Стадии «предложено», «одобрено», «отправлено», «применено», «проверено», «откачено» это разные колонки времени. Старое поле `applied` таблицы `changelog` в схеме v1 не используется как факт применения, в сводке оно помечено `authoritative: false`.

## Экономические метрики (DEC-05)

- `cost_efficiency_v1 = attributed_organic_revenue / recorded_cost`, единица коэффициент. `roi_v1 = (revenue − cost) / cost × 100%`, отдельная метрика.
- Затраты только из явно введённого набора (`inputs.costs`: сумма, валюта, дата, подпись). Записи вне периода и некорректные не суммируются, но считаются (`cost_items_outside_period`, `cost_items_invalid`).
- Выручка это `inputs.attributed_revenue` с методом атрибуции. Общая выручка GA4 (`ga4_revenue_all_channels`) не органическая и в формулу не подставляется.
- `null` с причиной: `recorded_cost_missing`, `recorded_cost_invalid`, `recorded_cost_zero`, `attribution_unknown`, `currency_mismatch` (больше одной валюты затрат или валюта выручки другая). Вычисления на `Decimal`.
- Прежний `POST /reporting/metrics`: `null` вместо 0 для отсутствующих затрат; поле `hitl_efficiency_percent` удалено, доля автоматических действий называется `automation_share_percent` и не является эффективностью HITL.

## HITL Execution Success v1

Когорта: логические операции с `approval_id`, созданные в периоде. Повторные строки одной операции (попытки) не множат счёт; берётся строка с наибольшим моментом `updated_at` (сравнение по времени, а не по тексту). Знаменатель: `verified`, `failed`, `conflict`, `verification_failed` и откатанные операции в состоянии `rolled_back` (так их помечает журнал исполнения). Откат после границы периода возвращает операции исход `verified` только при `verified_at` до границы; без `verified_at` исход к границе неизвестен, и операция считается незавершённой. Числитель: `verified` без отката до границы периода (откат позже границы в отчёт не попадает). Откат убирает операцию из числителя, но не из знаменателя. Незавершённые операции и `outcome_unknown` считаются отдельно, `coverage` = завершённые / когорта. Рядом: одобрения, отказы, ожидающие решения, максимальный возраст ожидания и медианное время рассмотрения (на границе периода), числа verified и rolled back. Экономия времени не измеряется: `time_saving` всегда `unavailable` с причиной `no_baseline_measurements`.

## Входы, снимки и sample

Данные, которых нет в коннекторах, приходят в `inputs` замороженным набором: `cwv`, `crawl_errors`, `tasks`, `operations`, `approvals`, `journal`, `costs`, `attributed_revenue`. Каждый блок нужен вместе со снимком в `inputs.snapshots` (`cwv`, `crawl_errors`, `tasks`, `ledger`, `economics`; у снимка `snapshot_id`, `captured_at`, `source`). Блок без снимка не принимается: строка `unavailable` с причиной `snapshot_missing`. Размеры списков ограничены (5000, затраты 1000), лишние поля и неверные типы отклоняются.

`data_mode: sample` не вызывает коннекторы, не пишет сырые таблицы и историю метрик, данные берутся из `sample_data`. Источник, которого в примере нет, остаётся `unavailable`. Метка есть в каждой строке (`data_mode`), в манифесте (`sample_data_not_measured_values`), в заголовке `X-Report-Data-Mode` и в имени файла (`-sample`).

## Манифест

`manifest_version`, `report_id`, `report_version`, `schema_version`, `generator_version`, `formula_versions`, период (с поясом и границами), `generated_at`, `data_mode`, `source_snapshots` (источник, `snapshot_id`, `captured_at`, состояние, причина, покрытие деталей), `files` (имя, sha256, размер, строки), `unavailable_files`, `content_hash`, правила CSV, колонки. Идентификатор снимка коннектора это хеш источника, периода, итогов, числа строк и времени чтения.

## API и права

Reporting-сервис: `POST /reporting/reports`, `GET /reporting/reports/{id}`, `GET /reporting/reports/{id}/manifest`, `GET /reporting/export/csv/{id}?slice=report|journal` (и прежние срезы). Везде обязателен `project_id`; отчёт другого проекта и несуществующий дают одинаковый `404 report_not_found`. Срезы `report` и `journal` для отчёта до схемы v1 дают `409 report_schema_unsupported`. Сервис не имеет собственной аутентификации и доступен только из внутренней сети.

API Gateway (`routes/protected/reports_routes.py`): `POST /api/projects/{id}/reports` (право управления, только `weekly` и `monthly`), `GET .../reports/{rid}/manifest`, `GET .../reports/{rid}/csv?slice=report|journal` (чтение), `GET .../reports` (список v1 проекта, новые сверху, до 100) и `GET .../reports/{rid}/rows?slice=report|journal` (строки как JSON из той же сборки, что и CSV; не более 5000, при превышении `truncated: true`) для экрана отчётов (AL-17). В reporting уходит `project_id` проекта, который разрешил доступ пользователю, а не значение из пути.

## Что не сделано и ограничения

- Gateway и orchestrator **не собирают** снимки CWV, обходов, задач и журнала из других сервисов: сейчас их передаёт вызывающий в `inputs`. Подключение к данным management и audit остаётся отдельной работой, как и плановый запуск по расписанию.
- Экран отчётов (вкладка «Отчёты» проекта) показывает список, манифест, строки и скачивание CSV. В режиме `sample` экран создаёт отчёт без `sample_data`: источники остаются `unavailable`, значения не придумываются. Описание экрана: [FRONTEND.md](FRONTEND.md).
- Строки GSC это ограниченная детализация (до 500 строк), группы запросов считаются по ним и показывают долю покрытия.
- Органическая выручка и органические сессии GA4 не определяются: фильтр канала не применяется. Атрибуцию задаёт пользователь.
- Реальные ответы Google проверены на подменённом клиенте, не на живом доступе.
- Старый `GET /reporting/reports/{id}` и CSV теперь требуют `project_id`.
- Нечисловые или отрицательные `clicks`, `impressions` и `position` в строках GSC дают `400 gsc_row_invalid`, а не ноль. Для блока обходов пустой `by_class` считается неверным входом (`crawl_counts_invalid`), нулевые ошибки передаются явными нулями по классам.
