# Semantic service: типизированные предложения, FF-Score и E-E-A-T (AL-5)

Документ описывает поведение `services/semantic_service` после AL-5. Отдельных контрактных файлов в `contracts/` нет: схема предложения живёт в коде semantic (`proposals/model.py`) и отдаётся запросом `GET /semantic/schemas/recommendation-version`. Согласование и исполнение (AR-3, AR-4, AR-6) читают схему оттуда, своей копии не заводят.

Все оценки в этом документе — эвристики приложения. Они не прогнозируют позиции, трафик или выручку и не доказывают причинную связь.

## 1. RecommendationVersion

Неизменяемая версия предложения об изменении одной страницы. Модель — `proposals/model.py`; поля, не описанные в схеме, отвергаются (`extra="forbid"`), неизвестный тип операции тоже.

| Поле | Смысл |
|---|---|
| `schema_version` | `recommendation_version/1` |
| `version_id`, `recommendation_id` | UUID версии и UUID самого предложения; у всех версий одного предложения `recommendation_id` один |
| `version`, `previous_version_id` | номер с 1; `previous_version_id` обязателен ровно при `version > 1` |
| `project_id`, `task_id` | проект (UUID) и необязательная задача |
| `target` | `origin`, `url` (каноническая форма), необязательная внешняя сущность `entity {kind, id}` (например, запись WordPress) |
| `evidence` | ссылки на данные аудита: `evidence_id` + `sha256`; не меньше одной |
| `operation_type` | `title`, `description`, `h1`, `schema_jsonld`, `content_edit`, `internal_link` |
| `execution_mode` | `managed` — есть управляемая запись через CMS-механизм; `manual` — только ручная задача, автоматическая запись не заявляется |
| `manual_reason` | обязателен ровно для `manual`: `cms_plugin_has_no_h1_write`, `cms_plugin_has_no_content_write`, `cms_plugin_has_no_internal_link_write` |
| `changes[]` | изменения; см. ниже |
| `preconditions[]`, `expected_checks[]` | выводятся из `changes`, а не пишутся вручную; валидатор сравнивает с повторным выводом |
| `limitations[]` | честные ограничения, например `before_observed_on_page_not_cms_snapshot` |
| `provider`, `model`, `prompt_version`, `generator_version`, `validator_version`, `provenance[]` | кто и чем сгенерировал; по каждому полю `source` = `llm`, `cache` или `deterministic` |
| `created_at`, `content_hash` | время и SHA-256 от канонического JSON существенных полей |

`changes[]`: `path`, `mode`, `before_state`, `before`, `after`, `cms_field`.

- `mode`: `set` (установить `after`), `remove` (явно удалить), `unchanged` (явно не менять). Пустое значение никогда не подставляется вместо отсутствующего: `after` задан только у `set`, у `remove` и `unchanged` он `null`.
- `before_state`: `missing` (поля нет, `before = null`) или `value` (значение есть, `before` обязателен; пустая строка — это значение).
- Допустимые пути: `head.title`, `head.meta_description`, `body.h1`, `head.jsonld`, `body.content_block:<id>`, `body.internal_link:<n>`. Остальные отвергаются.
- Для `body.internal_link:<n>` при проверке версии требуется совпадение origin с исходной страницей, включая схему. Прямая ссылка на ту же страницу и сегменты пути `.` или `..`, в том числе с кодированием точек, отклоняются. Одна версия содержит одно изменение. Подбор ссылок с учётом уже существующих на странице выполняется отдельно.
- `cms_field` указывает `title`, `description`, `jsonld`, а у привязанных к блоку версий также `h1` или `internal_link`. У ручных изменений без поля CMS значение равно `null`.
- Значение JSON-LD — каноническая JSON-строка, как её принимает плагин: `{"op":"set","field":"jsonld","value":"<JSON string>"}`; только базовые ключи `@context`, `@type`, `name`, `description`.

`content_hash` не включает идентификаторы, номер версии, время и `generated_at`/`source` в `provenance`: повторная генерация того же содержимого тем же провайдером даёт тот же хеш и не создаёт новую версию.

### Версии и идемпотентность
Хранилище только добавляет версии. Если содержимое совпало с последней версией — статус `existing`, новая не создаётся. Изменилось — создаётся `version + 1` со ссылкой на предыдущую, предыдущая остаётся в истории. Параллельные запросы разрешаются уникальными ограничениями БД: проигравший перечитывает последнюю версию и повторяет попытку (до трёх раз, затем `409 version_conflict`).

### Что проверяет валидатор
Один и тот же валидатор проверяет ответ LLM, значение из кэша, значение детерминированного пути и готовую версию:
длины (title 10–70, description 50–160, h1 5–120 знаков), управляющие и скрытые символы, HTML, заглушки («Официальная страница», «Заголовок страницы», голый адрес), неподтверждённые утверждения («лучший в…», «гарантия», «100 %», «сертифицирован», «бесплатно» и т. п. — разрешены только если есть в фактах страницы), корректность JSON-LD, совпадение `preconditions`/`expected_checks` с выведенными, `cms_field` и `execution_mode` с возможностями плагина, пересчитанный `content_hash`.

## 2. API

| Метод | Назначение |
|---|---|
| `POST /semantic/proposals` | создать предложения для запрошенных типов |
| `GET /semantic/proposals/{version_id}` | версия по идентификатору (при повреждённой строке — `500 stored_version_corrupted`) |
| `GET /semantic/recommendations/{recommendation_id}/versions` | история версий предложения |
| `GET /semantic/projects/{project_id}/proposals?limit=` | последние версии проекта |
| `GET /semantic/schemas/recommendation-version` | JSON Schema модели |
| `POST /semantic/ff-score`, `POST /semantic/eeat`, `GET /semantic/latest/{project_id}` | оценки (раздел 3) |
| `POST /semantic/drafts` | **снят**: `410 drafts_endpoint_removed`, замена — `POST /semantic/proposals` |

`POST /semantic/proposals`: тело — `project_id`, `target_url`, `evidence[]`, `facts` (title, description, h1[], text, lang, site_name, organization_name, jsonld_present, jsonld), `finding_codes[]` или явный `operations[]`, `schema_type`, необязательные `task_id`, `entity`. Если `operations` не указан, типы выводятся из кодов находок аудита (`title_missing`, `description_too_long`, `h1_missing`, `jsonld_missing` и т. д.). Автоматически генерируются `title`, `description`, `h1`, `schema_jsonld`.

Ответ — по элементу на каждый тип со статусом:

- `created` — новая версия;
- `existing` — то же содержимое уже последняя версия;
- `no_change` — предложенное значение совпадает с текущим;
- `needs_input` — фактов не хватает или кандидат отвергнут валидатором: `needs_input.missing` (что нужно собрать), `reason`, `issues[]` (коды причин). Шаблонный текст вместо этого не подставляется.

Ошибки: `422 proposal_rejected` с `issues[]` (например, `no_operation_requested`, `target_url_invalid`), `422` валидации тела, `409 version_conflict`.

### Правила данных
- `before` берётся из фактов страницы (результат аудита), а не из снимка CMS. Это записано в `limitations` (`before_observed_on_page_not_cms_snapshot`); перед записью плагин сверяет `before_digest` с реальным значением (CAS по предусловию).
- Если текущее значение неизвестно (например, `jsonld_present` не передан), предложение не создаётся: `needs_input` с `missing = jsonld_presence`.
- Несколько `h1` на странице — `needs_input` (`multiple_h1_manual_review`): какой оставить, решает человек.
- Обычная генерация сохраняет ручной режим для H1, редактирования контента и внутренних ссылок. Только отдельный [предпросмотр WordPress](WORDPRESS.md#подготовка-и-согласование-блока) допускает одну управляемую замену H1 или добавление ссылки. Предусловие `wordpress_block_v1` включает идентификатор сайта, SHA-256 исходного и ожидаемого содержимого и для ссылки ID назначения. Все они входят в хеш версии. Без этого предусловия формат прежних версий остаётся прежним.
- Внутренний `POST /internal/wordpress/proposals` принимает такую версию от Management с отдельным `X-Block-Proposal-Key`. Повтор последней версии с тем же хешем возвращает её без новой записи. Конфликт последовательности даёт 409. Решения по согласованию остаются в Management.

### Отображение для AR-3 / AR-4
Для команды плагина берутся `changes[i].cms_field`, `mode` и `after`: `set` → `{"op":"set","field":cms_field,"value":after}`, `remove` → `{"op":"remove","field":cms_field}`. Предусловия: `before_digest` (SHA-256 точной UTF-8 строки `before`; `state = missing` означает, что поля нет), `evidence_hash`, `target_in_project`. Ожидаемая проверка после записи: `field_equals_after` (SHA-256 от `after`), `field_removed`, `target_http_ok`. Хеш предложения для `proposal_hash` — `content_hash`; `proposal_version` — `version`.

## 3. FF-Score и E-E-A-T

### Принципы
- Формулы компонентов и веса не менялись. При полном наборе измеренных входов результат совпадает с прежним (проверено контрольными значениями в тестах).
- Недостающий вход больше не заменяется числом (раньше: 50, 30 дней, 0 и т. п.). Он остаётся `unavailable` с причиной.
- Значения с доступностью `estimated`, `proxy`, `mock`, `sample` показываются, но в полный балл не входят. В полный балл входят `measured`, `provided`, `derived`.
- Полный балл при недоступном компоненте — `null` со статусом `insufficient_data`.
- Частичный балл — отдельная формула `ff_score_partial_v1` / `eeat_partial_v1`: считается только по доступным компонентам, веса пересчитаны явно (`weights_applied`), указано покрытие (`coverage`) и `comparable_to_full_score: false`. Его нельзя сравнивать с полным.
- Пороги `< 40` и `> 60` — эвристические режимы (`rescue`, `maintain`, `growth`), не прогноз роста. Режим есть только у полного балла.

### ff_score_v1
`ff_score = 0.30·freshness + 0.40·familiarity + 0.30·quality`.

| Компонент | Входы (единицы) |
|---|---|
| freshness | `freshness_days_since_update` (дни, 0…3650), `serp_shift` (позиции, −50…50), `link_velocity` (0…100) |
| familiarity | `semantic_distance` (%, 0…100), `keyword_coverage` (%, 0…100), `eeat_score` (0…100, только полный `eeat_v1`) |
| quality | `cwv_grade` (`good`/`needs_improvement`/`poor`), `broken_links_count`, `schema_errors_count` |

Правила сборки входов (`scoring/assemble.py`):
- Метка источника `estimate`/`mock`/`sample`/`proxy` или суффикс `_degraded` понижает доступность значения; вызывающий может указать доступность явно в `input_availability`.
- `semantic_distance` и `keyword_coverage` из сохранённого анализа недоступны, если анализ шёл без SERP-текстов или без ключей: прежний пайплайн возвращал для них заглушки 100 и 0.
- `cwv_grade` — худшая из LCP, INP, CLS по данным аудита. Если одной метрики нет, оценка считается прокси и в полный балл не входит. FID не подменяет INP.
- `audit_findings: null` — находки не передавались (счётчики недоступны); `[]` — аудит прошёл, находок нет (счётчики равны 0).
- Счётчики `backlinks_count`, `brand_mentions`, `authoritative_outbound_links`, равные 0 и без указания источника в `input_sources`, считаются «не проверялось», а не «нет».

Ответ `POST /semantic/ff-score`: `formula_version`, `status` (`complete`/`insufficient_data`), `ff_score` (число или `null`), `components` (по каждому: `status`, `score`, `weight`, `inputs`, `missing_inputs`, `missing_reasons`), `weights`, `thresholds`, `mode`, `coverage`, `partial`, `heuristic`, `note`, `inputs` (по каждому входу: `value`, `unit`, `availability`, `source`, `observed_at`, `reason`), `eeat`.

> Следствие: пока для `link_velocity`, `serp_shift` и данных свежести нет реального источника (GSC/GA4/Яндекс — AL-9, AL-13), полный FF-Score будет `null`. Частичный балл при этом считается и показывается отдельно.

### eeat_v1
Веса 0.25 experience / 0.30 expertise / 0.25 authoritativeness / 0.20 trustworthiness. Сигнал `None` — «не проверялось». Компонент недоступен, если неизвестен любой его сигнал; `breakdown` содержит `null` для недоступных компонентов; `missing_inputs` называет недостающие сигналы. `has_https` выводится из схемы адреса. Это внутренняя эвристика, а не оценка Google.

### Хранение
`semantic_schema.ff_scores` и `eeat_scores`: `score` допускает NULL, добавлены `status` и `formula_version`. CHECK: `(status = 'insufficient_data') = (score IS NULL)`, диапазон 0…100 (NaN и Infinity отвергаются), статус из `complete`, `insufficient_data`, `legacy_estimated`. Строки, записанные до AL-5, получили `status = 'legacy_estimated'`, `formula_version = 'legacy'`: их баллы считались с подстановкой оценок, API возвращает их с признаком `legacy_estimated` и пояснением.

### Событие FFScoreRecalculated, schema_version 2 (`ffscore_recalculated/2`)
Маршрут `semantic.ffscore.recalculated`. Изменения относительно версии 1:
- `ff_score` — число 0…100 или `null`; `null` ровно при `status = insufficient_data`;
- добавлены `status`, `formula_version`, `schema_version`;
- `eeat_score` — число 0…100 или `null`; `eeat` — тот же число-или-`null` (алиас прежнего имени), больше не объект. Раньше потребитель, читавший `eeat` как число, мог сохранить объект в `current_eeat`;
- подробности E-E-A-T — в объекте `eeat_details` (`score_id`, `status`, `score`, `breakdown`, `partial`, `missing_inputs`);
- NaN, Infinity и значения вне 0…100 событие не пропускает.

Reporting-обработчик (`services/reporting_service/events/score_metrics.py`, AL-10) сохраняет в `metrics_history.metrics`: `ff_score`, `status`, `formula_version`, `schema_version`, `components`, `inputs`, `eeat_score` и его алиас `eeat` (число или `null`), `eeat_details` (объект). Ноль остаётся нулём, а не `{}`. Объект в `eeat` у событий версии 1 сохраняется как `eeat_details` и числом не считается. Значения NaN, Infinity, вне 0…100, нечисловые и несогласованные `status`/`ff_score` отвергаются: событие не попадает в историю. История отчёта (`aggregates.ff_score`) показывает `status`, `formula_version`, `eeat_score` каждой записи и `insufficient_count` — число пересчётов без полного балла.

### Потребитель: API проектов и панели (api_gateway)

Код: `services/api_gateway/score_view.py`. Блок `ffScore` в `GET /api/projects` и `GET /api/projects/{id}`: `total` (число или `null`), `status` (`complete | insufficient_data | legacy_estimated`), `formulaVersion`, `heuristic`, `legacyEstimated`, `freshness` / `familiarity` / `quality` (число или `null`; у новой формулы берётся `score` доступного компонента), `partial`, `coverage`, `timestamp`. С AL-10 у строк новой формулы добавлены `scoreId`, `inputs` (девять входов в порядке формулы: `name`, `value`, `unit`, `availability`, `counted`, `source`, `observedAt`, `reason`), `componentDetails` (`status`, `weight`, `inputs`, `missingInputs`, `missingReasons`), `weights`, `thresholds`, `mode`, `note`. `counted = false` означает, что значение (оценка, прокси, тест, образец) показано, но в полный балл не входит. У строк `legacy_estimated` этих полей нет: старые оценки не выдаются за наблюдения. Порога «устаревших данных» нет: свежесть показана датами `observedAt` и `timestamp`, вывод о давности остаётся за читателем. Недоступное значение остаётся `null`, нулём не заменяется. `GET /api/dashboard/stats`: `avgFFScore` — среднее последних баллов проектов только со статусом `complete` (оценочные `legacy_estimated` и `null` не участвуют), `ffScoreProjects` — число учтённых проектов; без таких проектов `avgFFScore = null`.

### Данные Search Console и внешние ссылки

Reporting получает итоговые clicks, impressions, CTR и average position отдельным запросом Search Analytics на уровне property с `dataState=final`. Это правило используется в summary проекта и при сборке отчётов. Разбивки date/query/page выгружаются ограниченным набором с `detail_coverage=limited`. При отказе запроса разбивки отчёт сохраняет сроки и значения полученного property aggregate. Пустой ответ агрегата получает `status=no_data` и значения `null`. Разница кликов в день доступна в `gsc.click_delta_per_day` вместе с обоими периодами и агрегатами. Для полей `link_velocity` и `serp_shift` нужны отдельные наблюдения. [Контракт Search Analytics](https://developers.google.com/webmaster-tools/v1/searchanalytics/query)

Полный аудит показывает `backlinks.status=unavailable`, пока источник обратных ссылок отсутствует. Списки доменов из старых снимков сохранены для истории. Management передаёт в scoring только счётчики обратных ссылок и упоминаний с указанным источником Reporting. Измеренный ноль сохраняется.

## 4. LLM-слой

Код: `llm/policy.py`, `llm/providers.py`, `llm/llm_cache.py`, `llm/llm_client.py`.

- Провайдеры вызываются по очереди (OpenAI-совместимый, затем Gemini). Первый ответ, принятый валидатором, побеждает. Ошибка, таймаут или отвергнутый ответ одного провайдера не прекращает попытки: следующий провайдер и затем детерминированный путь по фактам страницы. Прежняя утечка задач (`asyncio.wait` с `FIRST_COMPLETED`) и преждевременный fallback убраны.
- Таймаут на провайдера: 5 с для простых запросов, 15 с для сложных, не дольше общего бюджета на запрос. Просроченный вызов отменяется и дожидается отмены (`wait_for`).
- Исключения провайдеров изолированы и типизированы (`ProviderError.code`); ключи и тексты исключений в логи и ответы не попадают.
- Ключ кэша: `sha256` от (`scope` проекта, хеш входных данных, провайдер, модель, версии prompt / schema / validator, параметры запроса), TTL 7 дней. Без `scope` кэш не используется. Значение из кэша повторно проходит валидатор. Недоступный Redis — промах кэша, а не ошибка.
- Данные страницы передаются между маркерами `<page_content>`, управляющие символы и маркеры вычищаются, объём ограничен 6000 знаками; это снижает, но не исключает prompt injection, поэтому любой ответ проходит валидатор.

## 5. Миграция `20261104_001_semantic_al5`
Накат: nullable-баллы, `status`/`formula_version` с заполнением `legacy_estimated`/`legacy` для существующих строк, CHECK-ограничения, таблица `semantic_schema.recommendation_versions` (уникальные `(recommendation_id, version)` и первая версия на `(project_id, target_url, operation_type)`, триггер запрета UPDATE). Данные не удаляются.

Откат отказывает без изменений, если есть строки с `NULL`-баллом (NOT NULL восстановить нельзя) или сохранённые версии предложений (откат стёр бы историю). Схема зеркалируется в `database/init_schema.sql`, `database/models.py` и `scripts/migration_policy.py` (`CORE_TABLES`).

## 6. Проверка
AL-10: контрольный пример формулы (баллы 78, 67, 80.8 → 74.44) в `test_ff_score_calculator.py`, состав `ffScore` в `test_api_score_transparency.py`, метрики Reporting в `test_reporting_score_metrics.py`. На фронтенде: `ProjectFFScore.test.tsx`, `ffScoreInputs.test.ts` (таблица входов и CSV с экранированием формул).

`tests/unit/test_ff_score_calculator.py`, `test_eeat_analyzer.py`, `test_llm_policy.py`, `test_semantic_proposals.py`, `test_semantic_proposals_extra.py`, `test_semantic_scoring_api.py` входят в профиль `semantic` и работают без сети и БД. `tests/integration/test_semantic_postgres.py` и `test_migrations_postgres.py` требуют PostgreSQL (`TEST_PG_ADMIN_URL`) и без него пропускаются.

## 7. Известные ограничения

В существующем подключении GSC и GA4 адрес обновления токенов задан сервером. Принимаются конфигурации Google для `googleapis.com`. Исторический URI `https://accounts.google.com/o/oauth2/token` приводится к `https://oauth2.googleapis.com/token`. Другие адреса отклоняются при сохранении и при чтении уже сохранённых credentials. [Контракт Google OAuth](https://developers.google.com/identity/protocols/oauth2/web-server)
- Полный FF-Score `null`, пока нет источников свежести, сдвига SERP и динамики ссылок.
- `before` берётся из аудита страницы, а не из снимка CMS; точная сверка — на стороне плагина по `before_digest`.
- Management-оркестратор принимает валидный `ff_score = null` с `insufficient_data` и запрашивает `/semantic/proposals`; обработка evidence и решений описана в [MANAGEMENT.md](MANAGEMENT.md).
- Автоматическая генерация `content_edit` не реализована. Предложения внутренней перелинковки выдаёт `POST /semantic/internal-links` (раздел 8, AL-14), но не превращает их в `RecommendationVersion`: каждое остаётся ручной задачей.

## 8. Анализ текста, Content Gap, ключевые слова и перелинковка (AL-14, ТЗ §9.2, AC-05)

Код: `analysis/text.py`, `keywords.py`, `keyword_coverage.py`, `reference_corpus.py`, `content_gap.py`, `semantic_distance.py`, `internal_links.py`, `pipeline.py`. Все методы версионированы, параметры закреплены константами и возвращаются в ответе (`inputs.versions`).

### Основной текст страницы
Аудит (`services/audit_service/page_evidence.py`, `corpus_fields`) берёт текст из `main`, `article` или `body` без скриптов и стилей, до 20 000 знаков на страницу, и передаёт его в `CrawlCompleted` вместе с внутренними ссылками (до 100), `noindex` и `canonical`. Раньше анализ получал title, description и h1 первых десяти страниц вместе с текстами находок аудита; находки в контент больше не входят. Публичный аудит HTML не хранит: тогда анализ использует мета-поля, и это видно в `inputs.text_source` (`content_text`, `pages_text`, `pages_meta_only`, `none`). Сага Management берёт `text` либо текст из запечатанного `page_evidence`.

### Нормализация, ключевые фразы, покрытие (`text_norm_v1`, `kw_import_v1`, `kw_extract_v1`, `coverage_v1`)
- Токен: буквы и цифры после NFKC, нижнего регистра и `ё → е`. **Морфология не учитывается:** «аудит» и «аудита» разные токены. Это ограничение метода.
- Импорт фраз (`keywords`, источник `user_import` или `gsc_queries`): дедуп по токенам, до 200 фраз, до 120 знаков и 8 слов; отброшенные возвращаются с причиной.
- Локальное извлечение (`keyword_suggestions`): фразы из 1–3 слов, минимум 2 вхождения, порядок детерминирован; число рядом с фразой это вхождения в этом тексте, а не спрос. **Частотности (`volume`) нет:** независимого источника нет, GSC им не является.
- Покрытие: фраза найдена, если её токены идут подряд. Нет фраз или текста: `coverage = null`, `status = unavailable`, `reason` (`keywords_missing`, `target_text_missing`), а не 0 %.

### Эталонный корпус (`reference_corpus_v1`) и Content Gap (`content_gap_v1`)
- `reference_corpus`: до 10 текстов с `url`, `fetched_at` и `license` (право использования). Нет любого из трёх: элемент принимается, но `provenance_complete = false`, и это видно в результате и на экране. Старый `serp_top10_texts` принимается так же и помечен `origin = serp_top10_texts_legacy`. Тексты в БД не сохраняются, только идентификатор (хеш), адрес, дата, право и длина.
- Content Gap: `gap = max(0, среднее покрытие эталонов − покрытие цели)` в п. п.; `missing_keywords` — фразы, которых нет в цели, но они есть в эталонах, с долей эталонов, по убыванию. Нет эталонов, фраз или текста: `gap = null`, `status = unavailable`.
- GSC не источник текстов конкурентов. Без эталонного корпуса Content Gap и расстояние не считаются, а FF-Score получает `unavailable`.

### Сходство (`tf_cosine_v1`)
Косинус частот токенов, расстояние `(1 − (0.7·среднее + 0.3·минимум)) · 100` по первым десяти эталонам. Контрольный пример: цель «seo аудит сайта» и эталоны «seo аудит сайта цены», «seo аудит цены тарифы» дают 32,16 (среднее 0,7217, минимум 0,5774). Нет эталонов или текста: `null` вместо прежних 100. Причина (`reason`) передаётся в оценку FF-Score.

### Внутренняя перелинковка (`internal_links_v1`)
`POST /semantic/internal-links`: `root_url`, `pages[]` (`url`, `status_code`, `title`, `h1`, `text`, `links`, `noindex`, `canonical`, `keywords`; до 200 страниц), `forbidden_urls`. Предложение «со страницы A на страницу B» возникает, если в тексте A уже есть тематическая фраза B (h1, часть заголовка, заданное ключевое слово; однословные только заданные). Исключаются: другие origin, ответ не 200, `noindex`, неканоническая страница, запрещённые адреса, самоссылки, повторы и ссылки, которые уже есть на странице. Не больше 3 предложений на страницу-источник и не ближе 20 слов друг к другу, не больше 50 всего (`truncated`). В ответе: `anchor`, `phrase_origin`, `position` (индекс слова и доля), `context`, `reason_code`. У каждого предложения автоматического подбора `execution_mode = manual` и `manual_reason = cms_plugin_has_no_internal_link_write`: это ручная задача, а не заявка на запись. Якорь выдаётся в нормализованной форме (нижний регистр), регистр и склонение выбирает редактор. Сервис ничего не сохраняет и не публикует; экран появится в AL-17.

### Ответы шлюза
- `POST /api/content/analyze`: `score` это покрытие фраз, а без данных `null` с `scoreReason`; `uniqueness` не измеряется (`null`, раньше 0 %); добавлены `keywordCoverage`, `contentGap`, `referenceProvenanceComplete`, `textSource`.
- `POST /api/keywords/search`: `volume = null`, показы GSC в `impressions` (сумма по сохранённым строкам детализации, `impressionsScope`), позиция взвешена показами, CTR = клики / показы. Отслеживаемое слово хранит `volume` только введённый пользователем (`volumeSource = user_provided`); записи до AL-14 помечены `legacy_unverified`.

### Что не проверено
Работа на реальном обходе большого сайта и на реальных эталонных текстах; качество подбора якорей на русском языке без морфологии оценено только на контрольных примерах.
