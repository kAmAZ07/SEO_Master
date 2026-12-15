# Проверки и матрица требований

Документ задаёт воспроизводимые проверки и ожидаемые свойства. Результаты конкретной ревизии хранятся в CI и PR. Наличие теста или успешный unit-набор не является формальной приёмкой всего AC.

## Среды и команды

Backend требует Python 3.11, точную версию uv и раздельные hash-locks из [DEPENDENCIES.md](DEPENDENCIES.md). Frontend использует Node/npm и package-lock, закреплённые CI. PHP executable передаётся явно; signed-package проверки требуют sodium. Профиль устанавливает зависимости в отдельный venv и проверяет tracked-source snapshot, без рабочего `.env`.

```text
python -B scripts/backend.py lock --check
python -B scripts/backend.py check management
python -B scripts/backend.py check client
python -B scripts/backend.py check api
python -B -m unittest discover -s tests/platform -v
python -B -m tests.wordpress.run --php <explicit-php-with-sodium>
```

Остальные backend-профили: `audit`, `semantic`, `reporting`, `tilda`. Frontend: `tsc --noEmit`, `npm run lint`, `npm test`, `npm run build` в `frontend/`. Полные обязательные команды, strict mypy/ruff и PostgreSQL-набор определены в `.github/workflows/ci.yml`; общий интерфейс — `scripts/project.py` / `scripts/project.ps1` / `Makefile`.

Tilda read-only/manual Beta: [контракт и ограничения](TILDA.md). Профиль `tilda` проверяет документированный read-протокол на fixtures и отсутствие upstream-записи. `tests/integration/test_tilda_postgres.py` запускается с `TEST_PG_ADMIN_URL` только на изолированном разрешённом PostgreSQL: миграции, durable ACK, dedup, квота, leases, scope и отдельное сравнение одобренной версии. Frontend проверяет восстановление по тому же check ID и отклонение ложных успешных ответов. Эти уровни не доказывают доставку реального callback, работоспособность аккаунта Tilda или автоматическую публикацию.

Настоящий CMS/HITL стенд запускается из management-test окружения:

```text
python -B -m tests.wordpress.native_contract --docker-context <context> --plugin-revision HEAD --with-management --with-apps
```

Он создаёт собственные помеченные временные Docker-ресурсы, использует закреплённые образы и проверяет принадлежность перед очисткой. Не запускается на общей dev/staging БД. Без `--plugin-revision` пакет имеет all-zero source_commit и является working-source fixture; с параметром используются Git blobs указанного commit. Signing/HMAC/receipt ключи генерируются для теста. Baseline обновления синтетический: он не доказывает миграцию всех исторических версий.

### Схема Gateway (§18)

`python scripts/backend.py check api` после успешных тестов в отдельном процессе
генерирует OpenAPI из приложения без запуска сервера. В CI и локально проверяются
наличие операций, уникальность и непустота `operationId`, разрешимость локальных
`$ref` и отсутствие четырёх сгенерированных тестовых секретов. Команда печатает
SHA-256 JSON. Это структурные проверки, полную валидацию стандарта и проверку
прав на реальных запросах они не заменяют.

Для выгрузки выполните `python scripts/backend.py check api --openapi ../gateway.openapi.json`.
Укажите новый файл в существующем каталоге на файловой системе с поддержкой
жёстких ссылок. Существующий файл не перезаписывается. Без флага схема удаляется
вместе с временной копией исходников.

## Требование → проверка → ожидаемое свойство

| Требование / AC | Проверки | Ожидаемое свойство и уровень |
| --- | --- | --- |
| REQ-PUBLIC §6, AC-01 | `test_public_audit_core.py`, `test_public_audit_lifecycle.py` | Фиксированный сайт даёт ожидаемые findings и детерминированный top-5. Клиент не может увеличить лимиты. Дедлайн завершает задание и освобождает слот. Проверять отдельно выдачу результата через браузер. |
| REQ-SECURITY §5 и REQ-PUBLIC §6, AC-02 | `test_netpolicy.py`, `test_public_audit_rate_limit.py`, `test_audit_browser_pool.py` | Профили API и Audit. Разрешённый локальный сервер доступен в тестовом режиме. Запрещённый адрес и переход на него не достигают сервера-ловушки. Зависание ограничено дедлайном. |
| REQ-CORE §3.2, REQ-SECURITY §5 и REQ-SOURCES §8, AC-03 | `test_api_gateway_auth.py`, `test_project_access.py`, `test_domain_verification.py`, `test_google_auth.py` | Регистрация и обновление сессии, изоляция workspace, замена challenge и отказ старому токену. Контрактные проверки OAuth требуют дополнения реальным подключением тестового свойства GSC с минимальными правами. |
| REQ-SEMANTIC §9, AC-06 | `test_ff_score_calculator.py`, `test_prioritizer.py`, `test_management_priority_postgres.py`, `tests/e2e/hitl_browser.py` | Для полных данных известна версия формулы. Нехватка входов даёт неизвестное значение. В браузере проверяются явный ноль, история и сброс ручной оценки без публикации. |
| REQ-TILDA §13, AC-10 | `test_tilda_meta_injector.py`, `test_tilda_postgres.py`, [контракт Tilda](TILDA.md) | Проверяются привязка проекта, повтор webhook, квота и восстановление после истечения аренды. Даже одобренная задача Tilda не запускает автоматическую запись. Доступ к реальному аккаунту проверяется отдельно. |
| REQ-HITL §10, AC-07 | `test_management_approvals_postgres.py`, `test_management_execution_postgres.py`, `test_hitl_gateway.py` | Настоящий PostgreSQL: immutable версия/hash/target, actor и ownership, TTL и запрет неодобренной публикации. Proxy unit/stub отдельно проверяет передачу identity/references. |
| События HITL/outbox, AC-07/12 | `test_management_outbox_postgres.py`, `test_management_outbox_rabbitmq.py`, native HTTP stand | Atomic history/outbox, lease/stale ACK и повтор доставки без второго решения. PostgreSQL, настоящий RabbitMQ и HTTP/inbox проверяются отдельно; stub ACK не доказывает доставку брокером. |
| События AL-11: envelope/outbox/inbox, ТЗ §15.1 | `test_event_envelope.py`, `test_event_relay.py`, `test_event_inbox.py`, `test_event_outbox_postgres.py` | Событие и бизнес-запись фиксируются или откатываются вместе; повтор и параллельная доставка не дублируют эффект; аренда перехватывается после сбоя relay. PostgreSQL + unit с подменой брокера (docs/EVENTS.md) |
| Устойчивость событий AL-16: повторы 10/60/300 с, DLQ, breaker, маскирование, replay, алерты, ТЗ §15 | `test_event_breaker.py`, `test_event_redaction.py`, `test_event_resilience.py`, `test_event_replay.py`, `test_event_health_alerts.py`, `test_event_failures_postgres.py`, `test_event_breaker_redis.py`, `test_event_alerts_webhook.py` | Повторы идут по расписанию, затем DLQ; breaker открывается по доле ошибок в окне 5 минут и общий для реплик; секреты не попадают в `failed_events`; replay только для owner/admin и с журналом; алерт доходит по HTTP и не чаще cooldown. Unit с подменой брокера и БД; PostgreSQL и Redis (docs/EVENTS.md) |
| Сигналы источников AL-9: состояния, происхождение значений, исходящие ссылки, ТЗ §8, §14.4 | `test_source_health.py`, `test_source_connectors.py`, `test_outbound_links.py` | Сохранённый ключ не равен доступу; 401/403/429/5xx, отзыв, сеть и таймаут дают разные состояния без текста исключения; при отказе и `no_data` числа `null`, не 0; итоги GA4 отдельным запросом; исходящие ссылки не выдаются за входящие. Настоящие классы исключений библиотек и `httpx.MockTransport`, без сети (docs/SOURCES.md) |
| Ключевые слова, Content Gap, перелинковка AL-14, ТЗ §9.2, AC-05 | `test_semantic_analysis.py`, `test_semantic_analysis_api.py`, `test_audit_page_corpus.py`, `test_management_content_text.py`, `test_keywords_and_content_routes.py` | Контрольные примеры версий методов; без фраз, текста или эталонов значения `null`, а не 0/100; импорт, лимиты и ReDoS-подобный ввод; перелинковка исключает чужие, неканонические, noindex, ненайденные страницы, самоссылки и повторы; основной текст вместо находок аудита; показы GSC не называются объёмом. Чистые функции, подменённая сессия и SQLite (docs/SEMANTIC.md) |
| Отчёты weekly/monthly, схема v1, манифест, метрики DEC-05, AL-15, ТЗ §14, AC-11 | `test_report_v1.py`, `test_report_v1_service.py`, `test_reports_routes.py`, `test_metrics_calculator.py` | Золотые наборы weekly и monthly посчитаны вручную; одинаковые сохранённые данные дают одинаковые байты, порядок входов не влияет; период, часовой пояс, null/0, валюты, Decimal; веса позиции и CTR из сумм, без умножения строк; HITL: откат, незавершённые, попытки; CSV: формулы, отрицательные числа, кавычки, кириллица; sample помечен; чужой проект получает 404 без байтов. Подменённые клиенты Google, запись в список вместо БД (docs/REPORTS.md) |
| Экраны AL-17: доказательства страниц, отчёты, состояние источников, ТЗ §14.4 | `test_audit_pages_routes.py`, `test_audit_pages_postgres.py`, `test_reporting_reports_postgres.py`, `test_reports_routes.py`, `test_report_v1_service.py`, frontend `auditEvidenceAPI`/`reportsAPI`/`PageEvidencePanel`/`ProjectReportsTab`/`SourceHealthPanel` tests | Нет html и ссылок в ответе статуса; владелец проверяется до чтения; лимит ≤100; `verified` только при совпадении хеша; пустое значение не становится нулём; `sample` всегда помечен; поздний ответ не подменяет текущий; текст чужого сайта выводится как текст. Уровень: unit и PostgreSQL вручную, браузерного сквозного прогона с настоящим backend нет |
| REQ-CRAWL §7, AC-04 (AL-8) | `test_audit_url_normalizer.py`, `test_audit_crawl_frontier.py`, `test_audit_job_recovery.py`, `test_audit_job_recovery_postgres.py` | Одна нормализация для root, seeds, ссылок и редиректов без слияния разных страниц; восстановление задания после падения воркера без потери и дубля результата, fencing, одно `CrawlCompleted`. PostgreSQL-тест запускается вручную с `TEST_PG_ADMIN_URL`. Реальный браузер не проверяется (docs/CRAWL.md). |
| REQ-CRAWL §7.2, §15.5 (AL-12) | `test_audit_schedule.py`, `test_audit_rate_limit.py`, `test_audit_browser_pool.py`, `test_audit_benchmark_corpus.py`, `test_crawl_schedules_postgres.py` | Cron и DST, политики пропуска, один запуск на слот при гонке реплик, отказ без авторизации; лимит на origin и `Retry-After`; закрытие контекстов браузера на подменном движке. Бенчмарки и их границы: `docs/BENCHMARK.md`. PostgreSQL-тест вручную; реальный браузер в CI не запускается. |
| REQ-EVIDENCE §7, AC-07 | `test_audit_evidence_postgres.py`, `test_management_preparation_postgres.py` | Сохранённые evidence и версия, точные snapshots, один intent→frozen переход; отмена и поздние callbacks не разрешают запись. |
| REQ-CORE §3.2, REQ-PLATFORM, AC-03/12 | `test_management_migrations_postgres.py`, `test_management_canonical_postgres.py`, `test_runtime_foundation_postgres.py` | Пустая БД и обновление с `20261109_002_canonical` до head. При повторном запуске сохраняются задачи и согласования двух владельцев на одном домене, права, представление, индекс и функция. До канонической привязки непустая база Management без подтверждения владельцев блокируется с откатом транзакции как до создания ledger, так и с него. |
| REQ-HITL §10.2, AC-08/09 | `test_management_recovery_postgres.py`, `test_management_preparation_postgres.py`, `test_management_recovery.py`, `test_client_recovery.py`, `test_client_preparation.py` | Durable leases, deadlines и общий budget; restart и конкурентный claim не создают новый apply. Неизвестный исход допускает только status/receipt той же операции. |
| REQ-VERIFY §12.3, AC-09 | `test_public_verifier.py`, `test_management_verification_postgres.py` | Anonymous policy-enforced fetch, missing/empty/duplicate predicates, durable retry и late-report fences; receipt не становится verified без публичных фактов. |
| AC-09, сбой CMS после commit | `python -B -m tests.wordpress.native_contract --docker-context <context> --plugin-revision HEAD --with-management --with-apps` | После потери ответа и перезапуска Client приостанавливается HTTP WordPress. Management сохраняет `outcome_unknown` и назначает повтор status. После получения подписанной квитанции воркер завершается по SIGKILL до отправки отчёта. Проверяются истечение аренды, новая аренда для той же операции, независимый verify, один запрос apply в Apache и одна запись в ledger. |
| §18, AC-07/08/09, OpenAPI | `test_api_gateway_protected_routes_layout.py`, `test_hitl_gateway.py` | В сгенерированной схеме Gateway проверяются Bearer, обязательные ссылки на одобренную версию, отдельный ID операции, запрет дополнительных полей, статус и откат. Права и принадлежность проекту проверяются запросами к маршрутам. |
| REQ-VERIFY §12.4, AC-09 | Client rollback tests, PHP contracts, Management PostgreSQL verification suite | Явный rollback, текущие права, точный original.before, отказ drift/повторного rollback, самостоятельные receipt и verify. Scripted store не доказывает реальные SQL locks. |
| REQ-WP §11.2–11.4, AC-08 | `tests/wordpress/native_contract.py`, `native_authority.py`, `app_http.py` | Настоящие REST/mysqli/PostgreSQL/Redis/RabbitMQ и собранные сервисы: CAS, deadline после ожидания lock, same-op конкуренция, SIGKILL до write и после CMS commit, service-only recovery без повторной мутации. |
| REQ-WP §11.4, AC-07/08/09 | `test_semantic_proposals.py`, `test_management_proposals.py`, `test_hitl_gateway.py`, `test_public_verifier.py` | Предпросмотр блока требует права MANAGE. Подмена хеша, фактов, сайта, неподходящая область ссылки, отзыв доступа и неоднозначный публичный HTML исключают успех. |
| REQ-WP §11.4, AC-08/09 | `tests/wordpress/native_authority.py` с `--with-management` у native_contract | Подписанный предпросмотр H1 и ссылки, реальная запись и сверка HTML, отказ при изменении соседнего абзаца, побайтовое восстановление и повтор команды. Вызовы между сервисами подменяются локальными функциями. |
| REQ-HITL §10.2, REQ-WP §11.4, AC-07/08/09 | `python -B -m tests.e2e.hitl_browser --docker-context <context> --plugin-revision HEAD` | Браузер проводит согласование и откат title. Дополнительно HTTP-клиент создаёт версии H1 и ссылки через Gateway, Management, Client и Semantic, проверяет отсутствие записи до apply, затем verified и rollback_verified. Задачи и факты аудита подготовлены в изолированной БД. |
| REQ-WP §11.4, AC-08 | `tests/wordpress/field_matrix.py` | Post/page × missing/empty/Unicode × set/remove: persisted title/description/JSON-LD, signed status/receipt, anonymous HTML, точный rollback; post_title/content неизменны. Прямой CMS contract, без заявления о Semantic/browser workflow. |
| REQ-WP §11.5, AC-08 | `test_plugin_package.py`, `package-contract.php`, `tests/wordpress/native.py` | Настоящие cryptography/sodium: pinned key, подпись manifest и всех payload-файлов, canonical invalid signatures, Git provenance, budgets/traversal/ambiguous ZIP denials; real Plugin_Upgrader install/update, отказ исполнения tampered candidate и активации без trust. |
| REQ-HITL §10, REQ-REPORTS §14.4, AC-07/08/09 | HITL page, API-client, Redux и OperationDetails frontend tests | Видимые version/hash совпадают с решением; scoped GET и malformed identity не показывают чужие данные; late responses не восстанавливают старую операцию; snapshots инертны; просмотр не вызывает write. Unit/component, не browser E2E. |
| REQ-PLATFORM, AC-12 | `tests/platform`, `scripts/image_checks.py`, workflow image job | Locks/source inventory, guards и ownership cleanup; отдельно настоящие image builds и UID. UID probe переопределяет entrypoint и не доказывает lifespans/consumer readiness. |
| REQ-RELIABILITY §15.4, AC-12 | `test_recovery_archive.py` в профиле Management, [офлайн-проверка](BACKUP.md) | Границы 365 и 30 дней, расширенное окно повторов, несовместимая схема, неполный инвентарь, подмена архива и отсутствие исторического ключа. Синтетические события проверяют формулу RPO/RTO. Доказательство реальных сроков требует журналов целевой среды. |
| REQ-RELIABILITY §15.4, AC-12 | WordPress native HTTP suite, `tests/wordpress/restore_contract.py`, `test_management_execution_postgres.py`, `test_management_verification_postgres.py` | `pg_dump` с синтетического PostgreSQL и восстановление одной транзакцией в отдельный PostgreSQL без сети и опубликованных портов. Проверяются счётчики и хеши данных, расшифровка источника, подписи apply/rollback и маркер карантина. Реальные транзакции Management проверяют отказ исполнения старого `ready` и новых команд с сохранением чтения журнала. Backup-хранилище, retention, допуск после restore и время восстановления требуют отдельной staging-приёмки. |

## Браузерная проверка согласования

```text
python -u -B -m tests.e2e.hitl_browser --docker-context <context> --plugin-revision HEAD
```

Запуск требует management-test окружения и Docker Compose. Он использует контейнеры существующего native fixture, реальные Core/Management migrations, собранные API/Management/Client и frontend, подписанный WordPress ZIP и настоящий Chromium. `locks/browser.txt` задаёт отдельное окружение браузерного образа; версия Playwright согласована с audit через constraint.

Браузер входит через форму, проверяет видимые version/hash, отдельно одобряет и применяет предложение, читает receipt, ожидает независимый public verified и явно запрашивает rollback. Отдельно проверяются потеря настоящего ответа после apply, status-only обновление интерфейса, последовательные/конкурентные same-command retries и отказ rollback при manual drift. Матрица сравнивает UI с authoritative Management и настоящим WP ledger/полями.

До approval браузер отдельно задаёт входы priority_v1, сохраняет нулевой override, читает журнал и снимает override. Host сверяет revision и journal с PostgreSQL и подтверждает отсутствие approval и CMS-мутации от изменения очереди.

Конкурентный `503 storage_failure` не считается успешным apply: после завершения всех write-запросов тест требует подписанный status той же операции с исходными ID/hash. Новые apply/ID для такого исхода не создаются. Остальные ошибки проваливают проверку. Каждый итоговый receipt должен совпасть с исходным, managed snapshot — с ожидаемым after, ledger — содержать одну логическую операцию; число восстановленных через status результатов выводится отдельно от успешных ответов apply.

До входа в браузере HTTP-клиент запускает публичный аудит WordPress, регистрирует пользователя и создаёт проект через Gateway. Токен присоединения результата работает один раз. До подтверждения прав Gateway возвращает 403 при запросе полного аудита.

Для AC-03 сценарий дважды запрашивает challenge и по очереди размещает оба токена в файле тестового WordPress. Первый отклоняется с `token_mismatch`, второй подтверждает права через `verification/check`. После каждой попытки файл удаляется. Только тестовый процесс Gateway разрешает проверяющему HTTP-клиенту доступ к частному хосту `wordpress.test`. Запрет редиректов, лимиты ответа и интервал проверок сохраняются.

Через Gateway запускается полный Audit с бюджетом в одну страницу для каждого целевого URL. Только в тестовом процессе Audit для частного хоста разрешён `wordpress.test`. Management читает факты сохранённой страницы и сверяет ID обхода. Semantic по HTTP создаёт версию title из фактов без внешнего LLM. Тест задаёт ID записи WordPress, создаёт задачи через ORM и вызывает подготовку согласования через сервисный класс Management. Диспетчеризация пользовательской задачи через очередь проверяется отдельно.

После отката тест передаёт в Reporting снимок операции из ответа Management. Расчёт недельного отчёта использует `as_of` следующего понедельника без изменения часов БД. Внешние источники исключены. Через Gateway проверяются воспроизводимость манифеста, идентификаторы операции, версии и квитанции в журнале, SHA-256 обоих скачанных CSV. Это проверка экспорта явно переданного снимка. Автоматический сбор журнала и подключение GSC в этот сценарий не входят.

Для AC-12 до запуска Compose создаётся отдельный контейнер без сети со своим томом и случайной контрольной строкой. После очистки стенда сверяются ID контейнера, время старта, том и его содержимое. Проверка выполняется и при исключении в сценарии. Контрольный контейнер с одноразовым томом останавливается по ID после проверки владельца.

Все Compose-контейнеры используют уникальный owner/project и проверенные labels; очистка обращается только к этим ресурсам. Browser работает под UID10001/read-only в network namespace frontend с единственной внутренней сетью и настоящим loopback origin `http://127.0.0.1:8080`. WebCrypto использует штатную secure-context модель loopback origin. Context блокирует service workers и запросы вне этого origin. Конфигурация с синтетическими credentials находится в приватном temporary каталоге. Playwright traces, видео и полные call logs не публикуются: они могут содержать токены и введённый пароль.

## Проверка priority_v1

REQ-SEMANTIC §9.5 / DEC-04 / часть AC-06 проверяются `tests/unit/test_prioritizer.py`, `tests/integration/test_management_priority_postgres.py`, `tests/unit/test_hitl_gateway.py` и frontend tests `PriorityPanel`, `HITL`, `hitlAPI`. Unit проверяет контрольные значения, монотонность effort, границы, missing/zero и стабильные tie-break. Настоящий PostgreSQL проверяет формулу модели, SQL order до пагинации, scoped MANAGE/READ, атомарность журнала и rollback транзакции, гонку revision и сохранение override после audit/score/scheduler при stale identity map. Gateway проверяется на общей очереди двух проектов. Компонентные тесты проверяют authoritative order, unknown/zero, явный reason/revision, конфликт и инертный журнал. Это не доказывает остальные части AC-06 о score API/UI/CSV и источниках данных.

## CSV отчётов и аудита

Выгрузки используют UTF-8, запятую как разделитель и двойные кавычки для каждой ячейки. Текст с формульным префиксом, в том числе после начальных пробелов, получает апостроф. Преобразование применяется к значениям и динамическим заголовкам при экспорте. Исходные снимки отчётов и числовые метрики сохраняют свои значения. Браузерный CSV аудита сохраняет UTF-8 BOM для импорта в табличные редакторы.

Reporting-профиль проверяет результат через CSV parser, включая кавычки, запятые, Unicode, разные заголовки и отрицательные числа. Frontend-тест `auditCsv.test.ts` проверяет сериализатор, общий для обеих страниц аудита. Поведение конкретного табличного редактора при импорте и повторном сохранении требует проверки в целевой среде. [OWASP ASVS — защита выгрузок](https://cornucopia.owasp.org/taxonomy/asvs-5.0/01-encoding-and-sanitization/02-injection-prevention)

## Проверки безопасности публикации (§18)

| Требование | Воспроизводимая проверка | Критерий отказа и границы |
|---|---|---|
| Изоляция проектов, AC-07 | Профиль `api`, `test_hitl_gateway.py`, `test_project_access.py` | Совпадение домена не даёт прав на другое рабочее пространство. Для проверки реальных ролей PostgreSQL нужен также интеграционный прогон. |
| SSRF при проверке, AC-09 | `test_netpolicy.py`, `test_public_verifier.py` | Закрытые адреса блокируются до обращения к странице. Публичный запрос исключает административные cookies и редиректы. Политика сетевого выхода инфраструктуры проверяется отдельно. |
| OAuth и ключи, AC-12 | `test_project_integrations_service.py`, профиль `reporting` с `test_google_auth.py` | Нельзя переопределить адрес выдачи токена. Проверки с тестовыми данными не подтверждают реальный доступ к GSC. |
| Подлинность пакета и HMAC, AC-08/09 | `tests/wordpress/run.py`, `native_contract.py` | Проверяются подпись, привязки запроса и nonce. Повтор бизнес-команды с новым nonce сохраняет результат. Подменённый пакет не активируется. |
| Секреты, §18, AC-12 | `tests/e2e/hitl_browser.py`, `tests/platform/test_image_checks.py` | После публикации и отката проверяются stdout/stderr приложений, браузера и WordPress, история сборки, конфигурация и все слои семи образов приложений. Сканирование охватывает исходные и gzip-сжатые слои, включая файлы, удалённые позже. Неподдерживаемая кодировка слоя или точное совпадение с известным одноразовым секретом прерывают проверку. Производные значения, внешние журналы и другие образы требуют отдельного контроля. |
| XSS и CSV, AC-07/11 | `OperationDetails.test.tsx`, `auditCsv.test.ts`, `test_csv_exporter.py` | Строка из CMS остаётся текстом, формульный префикс обезвреживается при выгрузке. Нужна отдельная проверка импорта в целевой редактор. |

После проверки API, Management, Client, Semantic, Audit, Reporting и frontend
в журнале браузерного E2E появляется строка `E2E_ARTIFACTS` с JSON
`e2e-artifacts/v1`. В ней указаны коммит исходников плагина, SHA-256 тестового
подписанного ZIP, количество слоёв и SHA-256 байтов конфигурации каждого
проверенного образа из `docker image save`. ZIP подписывается одноразовым ключом.
Для сопоставления сборок сохраните запись вместе с ревизией приложения и ссылкой
на успешное задание CI. Одна строка не подтверждает успех последующей очистки.

Для выпуска дополнительно сверяют версии схем, права на стенде, отзыв и ротацию
ключей, отсутствие секретов в логах, артефактах и слоях образов. В манифесте
развёртывания указывают digest опубликованного манифеста образа из реестра.
Подставлять вместо него `config_digest` локального образа нельзя.

## Уровни доказательств и ограничения

Source review, unit/stub, native library, real database/CMS, image build/UID и staging/browser E2E — разные уровни. PHP memory/scripted SQL fixtures не доказывают InnoDB atomicity и crash recovery; такие свойства проверяет реальный стенд. HTTP 200, pending-list и CMS receipt не доказывают публичное verified. Обязательный skip/xfail, недоступная зависимость или стенд считаются незавершённой проверкой.

Команда `make e2e` проверяет изолированный сценарий через HTTP и Chromium. Полностью браузерный путь от ввода URL, внешний источник, пилот на целевом сайте, CDN и ротация ключей выпуска требуют отдельных испытаний. Технические ограничения CMS и trust bootstrap описаны в [WORDPRESS.md](WORDPRESS.md) и [PUBLISHING.md](../adapters/wordpress-plugin/PUBLISHING.md).
