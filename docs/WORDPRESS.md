# WordPress Connector: протокол v2

Версия плагина задаётся PHP header, constant и readme. Пакет имеет подписанный manifest; до распаковки требуется внешний verifier с pinned key и согласованным archive digest. Инструкция сборки/установки — [PUBLISHING.md](../adapters/wordpress-plugin/PUBLISHING.md).

## Область поддержки

Управляемые поля — title, description и ограниченный JSON-LD. Для H1 и внутренней ссылки предусмотрена отдельная команда с привязкой к помеченному блоку. Произвольный HTML остаётся ручной задачей. Receipt подтверждает CMS-запись, а публичное verified требует отдельного анонимного чтения; состояния и rollout/rollback authority описаны в [EXECUTION.md](EXECUTION.md).

Поддержка конкретной WordPress/PHP/theme/SEO-plugin комбинации требует отдельной матрицы по DEC-06. Закреплённые версии native fixture заданы в `tests/wordpress/native.py`; успешный отдельный fixture не подтверждает полную матрицу или release readiness.

## Доверительная граница и pairing
Администратор с `manage_options` задаёт `seo_master_project_id` и `seo_master_site_id` — canonical lowercase UUID (версии 1–5). Форма использует Settings API с nonce; настройки не публикуются через Settings REST. Неверное значение очищает привязку, а не включает wildcard.
В защищённой конфигурации окружения / `wp-config.php` нужны:
- `SEO_MASTER_KEY_ID`: ASCII `[A-Za-z0-9_-]`, 1–64 символа.
- `SEO_MASTER_HMAC_SECRET`: случайный секрет, 64–128 lowercase hex-символов.
- `SEO_MASTER_RECEIPT_SECRET`: отдельный независимый случайный секрет того же формата. Совпадение ключей, однообразные демонстрационные значения и неполная привязка отклоняются.
- `SEO_MASTER_TRUSTED_GATEWAY=1`: явное разрешение apply только для подключённого доверенного Gateway. По умолчанию apply закрыт.
Ни UI, ни REST не сохраняют секреты в `wp_options`, не показывают их и не пишут в логи. Прежний alias `WORDPRESS_HMAC_SECRET` не принимается.
HMAC подтверждает интеграционного principal, а не человека и не факт одобрения. `approval_ref` — ссылка, **не доказательство HITL**. Новый AR-4 Gateway получает frozen command только из Management: original user session, текущие actor/approver roles, canonical project/workspace, свежий DomainAuthorization, latest AL-5/evidence, approval/version/hash и состояние Task проверяются перед атомарным begin. Используется авторитетная запись, отдельный executor credential и короткий подписанный command deadline; отдельного bearer-envelope нет. Старый v1 dispatcher закрыт. Trusted gateway разрешается только для этого проверенного пути и отдельно разрешённого target.
Смена project/site или ротация ключей требует остановки публикации и reconciliation pending-операций. Ключ receipt нужно сохранять доступным для проверки исторических квитанций; keyring/бесшовная ротация здесь не реализованы. БД содержит только request hashes, receipts и nonce hashes, не signing keys.
## Маршруты
Все canonical routes начинаются с `/seo-master/v2`, без `/wp-json`, URL host, query, trailing slash, percent-encoding или повторных `/`. Для обычного HTTP это `/wp-json` плюс canonical route. WordPress `rest_route` используется как транспортный selector при plain permalinks, но не входит в подписываемый route; прочие query-параметры запрещены.
- `GET /capabilities` — публичное discovery: версии, наличие привязки, storage readiness, ограничения, допустимые targets/fields/operations. Не доказывает владение ключом; project/site не раскрывает. Нужен ingress rate limit, в том числе для этого маршрута.
- `POST /challenge` — подписанный challenge-response.
- `POST /snapshot` — аутентифицированный консистентный snapshot.
- `POST /dry-run` — проверка полного apply payload без изменения бизнес-полей и ledger операций.
- `POST /apply` — один атомарный управляемый набор.
- `POST /rollback/dry-run` — проверка обратной операции без бизнес-записей и reservation/guard.
- `POST /rollback` — отдельно одобренная обратная операция по durable original receipt.
- `GET /operations/{operation_id}` — durable status/receipt после потери ответа; те же HMAC-проверки. Неизвестный/чужой scope даёт 404.
Все POST требуют `Content-Type: application/json`. На границе лимит тела 16384 байта, глубины JSON 16; duplicate keys (включая escaped aliases), неверный UTF-8, literal/escaped NUL, лишние поля и неверные типы отвергаются. JSON object/list kind сохраняется до проверки составной схемы: changes обязан быть настоящим JSON array, каждая операция — JSON object; numeric-key objects (включая reordered keys) не преобразуются в lists. Имена объектов протокола фиксированы и не могут быть числовыми. REST не использует пользовательский id из тела как идентичность.
Все v1 PATCH (`meta`, `schema`, `interlinks`) и их прежние внутренние mutation helpers возвращают `upgrade_required`, HTTP 426. Legacy HMAC v1 также закрыт. Это намеренный отказ от небезопасной совместимости: Client Gateway должен получить отдельную v2-интеграцию; в этом изменении он не редактировался.
## HMAC v2: точные байты
Обязательные заголовки: `X-SEO-Project-ID`, `X-SEO-Site-ID`, `X-SEO-Key-ID`, `X-SEO-Timestamp`, `X-SEO-Nonce`, `X-SEO-Operation-ID`, `X-SEO-Signature`.
Timestamp — ровно 10 десятичных цифр unix seconds, окно ±300 секунд. Nonce — 32–64 ASCII символа `[A-Za-z0-9_-]`, криптографически случайный и новый для каждой транспортной попытки. Operation ID — UUID для apply/dry-run/status; для snapshot/challenge строго `-`. Status UUID в route и header должны совпадать.
Сообщение — следующие десять строк через LF, **без завершающего LF**:
1. `SEO-MASTER-HMAC-V2`
2. uppercase HTTP method
3. exact canonical route
4. lowercase hex SHA-256 **исходных байтов тела**, не повторно сериализованного JSON
5. timestamp header
6. nonce header
7. key-id header
8. project-id header
9. site-id header
10. operation-id header
Signature — lowercase hex `HMAC-SHA256(message, secret)`. Hex secret используется как ASCII-строка, не hex-decoded bytes. Сравнение через `hash_equals`. Любое изменение method/route/body/timestamp/nonce/key/project/site/operation требует новой подписи. Для GET тело пустое, digest — SHA-256 пустой строки.
Общие `tests/vectors/wordpress/v2.json` различают literal/escaped Unicode, composed/combining символы, пробелы, кавычки, слеши и U+2028/U+2029. Ключей в vectors нет: runner генерирует их в памяти и передаёт PHP только в transient test environment.
Nonce claim — отдельный autocommit INSERT с уникальным SHA-256 `(key_id + LF + nonce)` до бизнес-транзакции. Неверная подпись не создаёт claim. Успешная аутентификация расходует nonce даже при последующем schema/CAS conflict/rollback. Повтор transport nonce — `replay`, 409. Логический retry использует **тот же operation id и те же байты body**, но новый nonce/timestamp/signature.
## Snapshot, canonical digest и proposal
Snapshot request содержит только `project_id`, `site_id`, `entity_id`; `entity_id` — JSON integer 1…2147483647, не строка/URL/bool/float.
Snapshot содержит `entity_id`, `post_type`, `post_status` и `fields` с фиксированными `title`, `description`, `jsonld`. Каждое поле — либо `{"state":"missing"}`, либо `{"state":"value","value":"точные байты UTF-8 строки"}`. Существующая пустая строка отличается от отсутствия. Before/after хранятся в receipt целиком, а не восстанавливаются из предположений.
Storage mapping фиксирован: title → `_seo_master_meta_title`; description → `_seo_master_meta_description`; jsonld → `_seo_master_schema_jsonld`. Другие метаполя не редактируются.
Canonical JSON здесь — узкий контракт схемы, не универсальная реализация RFC 8785: ASCII object keys сортируются лексикографически, порядок arrays сохраняется, без пробелов, UTF-8/слеши/U+2028/U+2029 не экранируются, JSON quote/backslash/control escaping сохраняется. Дробных чисел нет. Digest — lowercase hex SHA-256 canonical JSON. Пустые JSON objects в этих структурах не используются. Не применять Unicode-нормализацию.
Apply/dry-run требуют **все и только** поля:
- `project_id`, `site_id`, integer `entity_id`;
- UUID `operation_id`, `task_id`, `proposal_version`, `approval_ref`;
- hex SHA-256 `proposal_hash`, `before_digest`, `expected_after_digest`;
- `changes`: непустой array, максимум три операции, не больше одной на поле.
`proposal_hash` = SHA-256 от `SEO-MASTER-PROPOSAL-V2` + LF + canonical JSON команды **без** `operation_id`, `approval_ref`, `proposal_hash`. Таким образом task/version/target/scope/changes/before/expected-after входят в hash. Gateway обязан отдельно связать `approval_ref` именно с этим hash; reference вместе с operation id входит в HMAC, request hash и receipt.
Request hash для идемпотентности — SHA-256 исходных body bytes. Даже другое оформление JSON с тем же смыслом под использованным operation id даёт `idempotency_conflict`, 409.
## Разрешённые изменения
Автоматический target — только опубликованные (`publish`) непарольные `post` и `page` на привязанном WP-сайте. Draft/private/revision/attachment/custom post types/парольные записи дают одинаковый отказ `target_not_found`. URL-to-post resolution отсутствует.
- `{"op":"set","field":"title","value":"..."}`: только managed SEO title, 1–512 UTF-8 bytes.
- `{"op":"set","field":"description","value":"..."}`: plain text, 1–2000 UTF-8 bytes.
- `{"op":"set","field":"jsonld","value":"JSON string"}`: максимум 8192 bytes; object с обязательными `@context:"https://schema.org"`, `@type` из `WebPage`/`Article`/`Organization`, `name`, необязательным `description`. Других ключей, graphs, URL, HTML или произвольной вложенности нет. Это basic JSON-LD, не обещание rich-result eligibility.
- `{"op":"remove","field":"..."}`: строго без value; after становится missing.
Unknown op/field, missing/null/empty/whitespace-only set values, лишние ключи, повторы поля, управляющие символы/NUL, `<`/`>`, XSS и oversize отклоняются **для всего набора до первой бизнес-записи**. PHP serialized-looking values также запрещены: прямое хранение таких строк нельзя передавать WP `maybe_unserialize`. Значения не «исправляются» санитайзером после одобрения. Новые apply и их dry-run дополнительно проверяют обратимость всего before: unsafe историческое значение в любом managed field даёт `unsupported_snapshot`, 422 до первой бизнес-записи; failed transaction не оставляет reservation.
Обычные команды метаданных не меняют `post_title`, H1, HTML и внутренние ссылки. Прежний `the_title` hook отключён. Наличие старых `_seo_master_h1`/`_seo_master_interlinks` не превращает их в реализованную capability.
Title/description выводятся через core/Yoast/RankMath filters; без SEO-плагина description выводится в `wp_head` с `esc_attr`. JSON-LD выводится с `JSON_HEX_TAG|AMP|APOS|QUOT`, не может закрыть script element. Существующие значения повторно проверяются перед выводом.
С Yoast/RankMath JSON-LD **manual/unsupported**: v2 отклоняет такую запись (`unsupported_field`, 422), graph filters оставляют сторонние узлы без изменений. Эта консервативная граница сохраняется до реальной merge/conflict compatibility matrix. Произвольная тема/плагин может создавать второй description/schema: публичный verifier обязателен, универсальное отсутствие дублей не заявляется.

### Подписанный снимок управляемого H1

`POST /seo-master/v2/target-bound/heading-snapshot` читает помеченный блок опубликованной записи или страницы. Запрос подписывается в существующем HMAC-контексте. В JSON передаются `project_id`, `site_id`, `entity_id`, точный `target_url` и новый 64-hex `challenge`. Проверка URL выполняется внутри транзакции после блокировки записи.

Поддерживается Twenty Twenty-Five с обычным верхнеуровневым блоком Gutenberg Heading уровня 1. В настройках блока задайте дополнительный класс `seo-master-managed-h1`. Принимается ровно один явно закрытый блок с простым текстом. Вложение, дубли, форматирование внутри заголовка, другая тема или объём исходника свыше 256 КиБ дают `unsupported_managed_heading`.

Ответ `heading_snapshot_v1` содержит исходные привязки и challenge, `protocol`, `key_id`, `heading`, `post_content_sha256` и `signature`. Хеш относится ко всем сохранённым байтам `post_content`. Client Gateway проверяет подпись и свежий challenge. Этот маршрут доступен для чтения. Для публикации нужны отдельная проверка публичного HTML, одобренная версия и поддержка публикации с откатом. Прежний `/snapshot` возвращает поля title, description и JSON-LD. [Структура блоков WordPress](https://developer.wordpress.org/reference/functions/parse_blocks/)

`POST /seo-master/v2/target-bound/heading-dry-run` добавляет к запросу снимка `before_sha256` и `replacement`. Первый параметр сверяется с текущим хешем, устаревший снимок даёт `precondition_conflict`. Второй содержит простой текст до 512 байт. WordPress вычисляет будущие байты заменой текста одного блока, сохраняя исходные байты остальных блоков. Равный текст сохраняет исходный хеш.

Подписанный ответ `heading_dry_run_v1` возвращает привязки запроса, исходный текст, `post_content_sha256` и `expected_post_content_sha256`. Предпросмотр работает в транзакции чтения с блокировкой записи. Правка контента и запись квитанции относятся к отдельному этапу публикации.

### Предпросмотр внутренней ссылки

Маршрут `POST /seo-master/v2/target-bound/link-dry-run` использует те же подпись, nonce и challenge. К полям `project_id`, `site_id`, `entity_id`, `target_url`, `challenge` добавляются `destination_id`, `destination_url` и `anchor`. Обе записи должны быть разными, опубликованными на одном сайте, без пароля и с точными постоянными адресами. Client Gateway проверяет оба URL в области подключения. WordPress блокирует записи в порядке ID.

Поддержан один верхнеуровневый блок Gutenberg `core/paragraph` в Twenty Twenty-Five с единственным атрибутом `className` со значением `seo-master-managed-link`. Текст абзаца должен точно совпадать с анкором. Предпросмотр оборачивает только этот текст в ссылку в памяти. Повтор маркера, неизвестная тема, вложенная разметка и уже оформленная ссылка дают `unsupported_managed_link`.

Ответ `link_dry_run_v1` связывает подписанные параметры с хешами исходного и ожидаемого `post_content`. Предпросмотр не создаёт операцию. При откате параметр `reverse: true` проверяет уже установленную ссылку и вычисляет хеш исходного абзаца.

### Подготовка и согласование блока

В локальном окружении выполните `python scripts/project.py bootstrap --mode dev` для добавления отдельного ключа `BLOCK_PROPOSAL_KEY`. Его получают только Management Web и Semantic. После обновления конфигурации пересоберите сервисы. Плагин должен быть установлен из подписанной сборки с поддержкой `set_block`.

`POST /api/projects/{project_id}/tasks/{task_id}/wordpress-preview` требует Bearer-сессию и право MANAGE. Для H1 нужна задача UPDATE_CONTENT, для ссылки ADD_INTERNAL_LINKS. Задача должна быть в состоянии PENDING без предыдущего согласования. Нужны действующее подтверждение домена и завершённый полный аудит точного URL.

Для замены единственного H1 из аудита передайте

```json
{"entity_id":42,"entity_kind":"post","field":"h1","text":"Мастерская зимней обуви"}
```

Для ссылки на опубликованную страницу того же проекта передайте анкор из помеченного абзаца и точное назначение

```json
{"entity_id":42,"entity_kind":"post","field":"internal_link","text":"Зимние ботинки","destination_id":73,"destination_url":"https://shop.example/catalog/boots"}
```

Management берёт URL из задачи, а исходные значения и хеши получает через подписанный предпросмотр Client Gateway. Semantic сохраняет неизменяемую версию. Ответ содержит `approval_id`, `recommendation_version_id`, `content_hash` и статус `pending`. При неподдерживаемой теме или разметке автоматическая подготовка прекращается (409), остаётся ручной путь. Общие операции с полями метаданных по-прежнему исключают H1 и ссылки. Список `target_bound_blocks` описывает возможности темы, пригодность конкретной записи проверяется отдельно.

После просмотра версии, явного одобрения и отдельной команды применения Gateway проверяет исходную публичную страницу. Команда `set_block` допускает один блок. Изменение сверяет хеш полного `post_content` под блокировкой и сохраняет квитанцию в той же транзакции. Изменение соседнего текста блокирует и применение, и откат. При откате восстанавливаются исходные байты, затем выполняется новая анонимная проверка. Для ссылки должны совпасть помеченный абзац, текст и адрес, а число ссылок на назначение должно измениться с нуля до одной и вернуться к нулю.

### Заголовок и автоматическое описание

Rank Math может использовать первый H1 для формирования description. При активном Rank Math для управляемой замены H1 требуется валидное явное описание `_seo_master_meta_description`. Проверка выполняется по заблокированному снимку при предпросмотре и перед первой записью. Если описания нет, вернётся `heading_description_required` (422). Изменение остаётся ручным до отдельного согласования description. Чтение снимка и восстановление прежней версии остаются доступны. Для любого изменения блока независимая проверка требует сохранения публичных title и description относительно исходной страницы.

### Проверка публичного H1

Для независимой сверки `PublicPageReader.check_managed_heading` анонимно получает HTML по точному URL без редиректов. Проверяется один активный элемент `<h1 class="wp-block-heading seo-master-managed-h1">` с ожидаемым простым текстом после декодирования HTML. Совпадения в заголовке темы недостаточно. Дубли маркера, дополнительные атрибуты и вложенная разметка исключают подтверждение. Это проверка исходного HTML без оценки CSS и выполнения JavaScript. Сам вызов не меняет состояние операции.

### Матрица метаданных со сторонними плагинами

На WordPress 6.8.3, PHP 8.3.28, MariaDB 10.11.19 и Twenty Twenty-Five 1.3 проверяются два отдельных сочетания. [Yoast SEO 26.2](https://downloads.wordpress.org/plugin/wordpress-seo.26.2.zip) и [Rank Math 1.0.282](https://downloads.wordpress.org/plugin/seo-by-rank-math.1.0.282.zip) устанавливаются по одному в отдельный одноразовый WordPress.

Для опубликованных post и page матрица проверяет signed pairing, dry-run без изменений, подписанную квитанцию, ровно один анонимно прочитанный title и description, rollback с восстановлением отсутствовавших и ранее заданных значений и запрет JSON-LD без записи в ledger. Заголовок записи и тело страницы сохраняются. Новая установка Rank Math требует подключить аккаунт или выбрать «Skip Now» в мастере настройки. До этого новые dry-run/apply возвращают `rank_math_setup_required` (422). Проверяются доступность сохранённой квитанции, повтор с тем же operation ID и откат даже после снятия настройки. [Мастер настройки Rank Math](https://rankmath.com/kb/how-to-setup/)

В CI задание `Signed WordPress with Yoast and Rank Math` загружает оба ZIP из каталога WordPress на runner и собирает подписанный коннектор из `HEAD`. Перед установкой каждого SEO-плагина скрипт сверяет закреплённый SHA-256. WordPress работает в закрытой контейнерной сети без публикации портов. Ошибка загрузки или несовпадение хеша прерывает проверку. В журнале должны быть результаты обоих сочетаний с версиями окружения.

Для локального повтора скачайте указанные ZIP в отдельный каталог и запустите команду из checkout с окружением для `native_contract` и доступом к тестовому Docker context.

```sh
python -B -m tests.wordpress.seo_plugin_matrix --docker-context default --plugin-revision HEAD --plugins-dir /path/to/seo-plugin-zips
```

Дополнительно на отдельных страницах каждого сочетания проверяются помеченные H1 и абзац с внутренней ссылкой. Сценарий сверяет публичную разметку и неизменность title и description, после отката сравнивает исходный текст побайтово и проверяет заголовок записи. В этой матрице вызовы идут напрямую в CMS. Согласование проверяется отдельно в Compose. Для RC требуется пилот на staging. Другие темы, настройки и версии требуют собственных прогонов.

## Транзакционная модель и fail-closed
Реализация в `includes/v2-store.php` требует обычный single-site-table mysqli/mysqlnd backend с trusted `$wpdb->prefix/posts/postmeta`, без `db.php` drop-in/sharding. Multisite/network activation и нестандартные database backends не сертифицированы.
Проверяются:
- InnoDB и utf8mb4 для posts, postmeta, operations и nonces;
- подходящие single-column primary keys, индекс post_id, схема ledger/nonce;
- autocommit=1, strict SQL mode, `innodb_flush_log_at_trx_commit=1`, отсутствие DB triggers при подтверждённом прямом TRIGGER grant текущему account (иначе metadata могла бы скрыть triggers и storage отклоняется);
- отсутствие уже открытой чужой транзакции; несовместимые настройки не меняются автоматически.
Role-only grants и неоднозначные/необычные SQL account names в этом ограниченном backend не поддерживаются. Права автоматически не расширяются; их согласование для изолированного стенда — отдельный gate.
**Отдельный deployment blocker:** WordPress 6.7 `wpdb::set_sql_mode()` по умолчанию удаляет `STRICT_TRANS_TABLES`/`STRICT_ALL_TABLES` как несовместимые режимы. Одного server-global strict mode недостаточно: проверяется эффективный `@@SESSION.sql_mode` после WordPress bootstrap. Поэтому на обычной default WP-сессии apply намеренно fail closed. Требуется отдельно согласованный и проверенный session profile на изолированном стенде; плагин не меняет `sql_mode` общей сессии автоматически и не ослабляет строгий preflight ради запуска.
SQL identifiers формируются только из trusted wpdb whitelist и проходят `%i`; внешние значения — только native bound parameters. Узкий `SM_V2_SQL` позволяет инъецировать transport; production `SM_V2_Mysqli` в `includes/v2-sql.php` использует текущий WP connection, без reconnect/retry. Константные SET/START/COMMIT/ROLLBACK выполняются отдельно без строк из запроса. `wpdb::query()` намеренно не используется: его автоматический reconnect+SQL replay может разрушить атомарность после потери соединения.
После START SERIALIZABLE транзакция удерживает metadata locks затронутых таблиц и повторно проверяет движки, индексы, ledger schema и обнаруженные triggers. Unique operation row резервируется до target lock. Existing same hash возвращает подписанный receipt, другой hash — 409. Неожиданная ранее committed NULL reservation — `needs_reconciliation`, а не повторное применение.
Затем `posts … FOR UPDATE` блокирует target; locking read postmeta по post_id защищает существующие строки и отсутствующие managed values через InnoDB next-key locks. Более 1024 meta rows, неоднозначные/дублированные managed keys, malformed/слишком большие значения — fail closed.
Под теми же locks проверяются before digest, весь допустимый after, expected-after digest. Записываются только действительно отличающиеся managed meta. Readback проверяет точные bytes/digest; SQL truncation/escaping/mixed state не выдаются за applied. Метаданные и terminal signed receipt коммитятся вместе.
WP `update_post_meta`/`wp_update_post`, revisions, publication hooks не вызываются. Native bindings сохраняют JSON/backslashes без лишнего `wp_unslash`/`wp_slash`; последующая WP meta cache invalidation — только после commit, в том числе при status/retry recovery. Это гарантия управляемых DB-полей, **не global exactly-once** сторонних hooks/уведомлений/произвольных plugins или replication failover.
SQL/write/postcondition failure вызывает rollback. Неопределённый COMMIT, ошибка rollback, неизвестный receipt или повреждённое состояние возвращают `needs_reconciliation`, 503. Потеря соединения не маскируется успехом. Lock wait/deadlock — безопасный конечный failure; caller может выполнить bounded retry только того же operation id/body с новым transport nonce.
Квитанция исходного ответа и recovered receipt сериализуются одинаковым canonical порядком. Между COMMIT и HTTP/cache invalidation возможен сбой: это не основание отправлять новую логическую операцию. Внешние page/CDN caches и public HTML проверяются отдельно.
Recovery использует явный `SM_V2_Store::schedule_cache_invalidation(entity_id)` только внутри транзакции успешных status/same-id apply/same-id rollback после проверки receipt schema/scope/signature (и rollback type). Очередь не читает target и не переписывает поля/ledger; callback вызывается только после COMMIT, exception даёт `needs_reconciliation`, следующий verified retry планирует его заново. HTTP response helper только сериализует ответ и выставляет no-store. Явная policy `no_op`/`applied_fields=[]` не планирует invalidation и не обещает исправлять кэш чужих изменений; original/guard/dry-run и невалидные receipts также не планируют его. Void callback и boolean результата `wp_cache_delete` не доказывают backend visibility и не различают cache miss/outage; это остаётся runtime gate.
## Receipt и восстановление потерянного ответа
Receipt связывает protocol/kind, receipt id, operation/project/site/entity/task/proposal ids, proposal hash, approval reference, raw request hash, before/after snapshots+digests, plugin version/key id, UTC applied_at, реально изменённые поля, outcome и warnings.
Outcomes: `applied_unverified` либо `no_op` (не увеличивает логические мутации). Ни receipt, ни HTTP 200 не означают `verified`.
Receipt key = binary HMAC-SHA256 от ASCII `SEO-MASTER-RECEIPT-KEY-V2` с отдельным ASCII receipt secret. Signature = hex HMAC-SHA256 от `SEO-MASTER-RECEIPT-V2` + LF + canonical receipt **без signature**, с полученным binary key. Challenge использует тот же выделенный signing context, но имеет `kind:"challenge"`, echo 64-hex challenge, exact project/site/key, UTC issued/expires (60 секунд); Gateway обязан проверить kind/scope/challenge/expiry/signature.
При timeout caller запрашивает `GET /operations/{same id}` с новым nonce. После nonce claim status выполняет собственные SERIALIZABLE begin/read/commit и locking `SELECT … FOR UPDATE`; actual store запрещает receipt reads вне транзакции. Нельзя унаследовать READ UNCOMMITTED и вернуть receipt другой ещё не зафиксированной операции. Найденный receipt повторно проверяется плагином по scope/request/signature. При 404 сначала сверяется snapshot; допустим retry **того же id/body**, не новая операция. `needs_reconciliation` — явный ручной/управляемый выход, не разрешение blindly replay.
Ledger/tombstones автоматически не очищаются; старый operation id не должен снова становиться новым. Автоматической очистки nonce нет; обслуживание retention/size требует отдельной безопасной политики. Storage outage не включает небезопасный cache fallback.
## Rollback v2
Rollback не использует caller-supplied inverse/changes/field values. Требуются **все и только** `project_id`, `site_id`, integer `entity_id`, собственные UUIDv1–5 `operation_id`, `task_id`, `proposal_version`, `approval_ref`, `reason` (1–1024 UTF-8 bytes, обычная plain-text validation), hex SHA256 `proposal_hash`, `original_receipt_id`, `original_request_hash`, `original_proposal_hash`, `before_digest`, `expected_after_digest`, а также UUIDv1–5 `original_operation_id`. Self-reference, неизвестные/недостающие поля и internal UUIDv8 запрещены.
Собственный proposal hash вычисляется от `SEO-MASTER-ROLLBACK-PROPOSAL-V2` + LF + canonical command без `operation_id`, `approval_ref`, `proposal_hash`. Поэтому domain отличается от обычного apply, а reason, original references и обе CAS-границы входят в hash. HMAC дополнительно связывает exact rollback route/body/operation; Gateway обязан проверить отдельное человеческое одобрение и полномочия, а не повторно использовать старый apply approval.
Original читается из durable ledger с `FOR UPDATE`; обязательны его подпись, protocol/kind, scope/entity, UUID/hash/schema/receipt-id semantics, before/after digests и соответствие applied_fields/outcome фактическому diff. Неизвестный/чужой target даёт `operation_not_found`; mismatch заявленных original receipt/request/proposal refs — `original_reference_conflict`. Поддерживается только original apply receipt (`operation_type` отсутствует либо `apply`), не rollback-цепочки. Исторический receipt без нового поля operation_type остаётся допустимым при прочих валидных полях.
`before_digest` обратной команды обязан быть original.after_digest; `expected_after_digest` — original.before_digest. Под target locks текущий **полный observed snapshot** сравнивается с original.after; любой drift даёт `precondition_conflict`, 409 без перезаписи ручных правок. Inverse выводится только из проверенного original.before. Restore — отдельный узкий store path, не ослабление ordinary set: он сохраняет missing/value/empty, точные UTF-8/Unicode/quotes/backslashes и bounded legacy strings до 8192 bytes на поле. Разрешены исторические TAB/LF/CR, но запрещены HTML delimiters `<`/`>`, NUL/прочие unsafe controls/DEL, malformed UTF-8, serialized/gadget-looking values и неверные state schemas. Неизменяемые before/after сохраняются целиком; весь restore batch проверяется до первого DELETE. Legacy strings, не соответствующие текущей render-схеме, не получают обход output validation. Unsupported historical before требует manual/reconciliation, а не небезопасного automatic undo. При смене SEO-плагина JSON-LD rollback остаётся запрещённым согласно текущей capability.
Original receipt не редактируется. Новый terminal receipt имеет `kind:"receipt"`, `operation_type:"rollback"`, собственные id/proposal/approval/request hash, reason и original operation/receipt/request/proposal linkage. Outcome — `rollback_applied_unverified` или `no_op`; ни один не означает public verification. Повтор того же operation id и exact body возвращает его аутентифицированный receipt **до** target CAS, даже если после rollback уже были ручные изменения. Другие bytes под тем же id дают 409.
### Durable single-use guard без нового DDL
Один дополнительный internal row хранится в прежней operations-таблице. Identity — SHA256 от `SEO-MASTER-ROLLBACK-GUARD-IDENTITY-V2` + LF + canonical object с **проверенными stored** `project_id`, `site_id`, `entity_id`, `original_operation_id`, `original_receipt_id`, `original_request_hash`. Guard PK — первые 16 bytes identity с UUID version nibble `8` и RFC variant `10`; полный 256-bit digest и все references сохраняются и сверяются. Новый rollback id, approvals, signatures/key ids/secrets не входят в stable identity. Public commands/original refs/status принимают только UUIDv1–5, поэтому internal UUIDv8 namespace закрыт.
Guard имеет отдельный `kind:"rollback_guard"`, guard_id/identity/references и first rollback operation/receipt/request references. Ключ подписи — binary HMAC-SHA256(`SEO-MASTER-ROLLBACK-GUARD-KEY-V2`, ASCII receipt secret); signature — hex HMAC-SHA256(`SEO-MASTER-ROLLBACK-GUARD-V2` + LF + canonical guard без signature, derived key). Ordinary receipt context этот kind не принимает. Key rotation не создаёт новый guard identity; недоступный старый signing key требует reconciliation, не обхода guard.
Порядок locks: new operation row → original row `FOR UPDATE` → guard PK → target. Новая NULL reservation разрешена только владельцу текущего INSERT в этой транзакции; ранее committed NULL, malformed/cross-kind/colliding guard или несогласованные references дают `needs_reconciliation`, не overwrite. Existing consumed guard проверяется вместе с first rollback receipt через bounded PRIMARY KEY lookup; full-ledger JSON scan, row cap и новый индекс/DDL не используются. Валидный consumed guard даёт `rollback_already_consumed`, 409 для другого operation id **до доступа к target**, даже если target вручную вернули к original.after. Любая ошибка/409 откатывает новую reservation.
Managed restore, новый rollback receipt и terminal guard фиксируются атомарно. Partial failure откатывает весь набор; ambiguous commit даёт `needs_reconciliation` и recovery по тому же operation id/body. Status/retry сохраняют receipt signatures/linkage и post-meta cache healing. Guard/tombstone и связанные receipts **нельзя удалять или очищать при retention/uninstall/restore**: потеря guard уничтожает эту гарантию; безопасная эксплуатационная политика пока отдельный gate.
Scripted store fixtures проверяют порядок ledger/target/write/save, освобождение reservations, точное восстановление legacy before, потерянный COMMIT response и same-id recovery. Реальные locks, process/DB crash и HTTP/cache visibility требуют native стенда, см. [TESTING.md](TESTING.md).
Гарантия узкая: single-use rollback данного original после уже выполненного rollback, включая последующий manual return to after. Это **не general target ABA/latest-generation detection до первого rollback**: A→B→A может иметь тот же snapshot digest; для history-sensitive CAS нужен отдельный generation token. Плагин не обещает такую защиту, global exactly-once или готовность RC.
## Установка схемы — только отдельно разрешённый стенд
Обычная активация и REST **не выполняют DDL**. Без таблиц v2 операции закрыты.
Код создания двух новых таблиц находится в `SM_V2_WPDB_Store::install_schema`. Он вызывается activation hook только при явном `SEO_MASTER_INSTALL_V2_SCHEMA=1` и административных capabilities. На пользовательском/общем WP и БД в рамках AR-5 его запуск запрещён. Перед разрешённым стендом нужны отдельное согласование, изолированные fixtures и проверенные права; после установки флаг убрать.
Не выполняется ALTER существующих posts/postmeta, автоматическая конвертация движков, destructive reset или удаление ledger. Uninstall пока сохраняет v2 ledger: безопасная decommission/purge-политика — отдельная задача.
## Проверки перед эксплуатацией

Команды и требования к средам — [TESTING.md](TESTING.md). Standalone PHP runner использует явный executable, `-n`, sodium, очищенное окружение, тайм-аут и ненулевой exit при провале или отсутствующем обязательном harness. Он проверяет source syntax/contracts/vectors, а не установку ZIP или настоящий WordPress/InnoDB.

Настоящий стенд должен проверять:

1. Activation/schema/preflight, REST HMAC/challenge/snapshot/dry-run/apply/status; неизменность post_title/content/revisions.
2. Параллельные same-op requests, same ID с другим hash, разные операции со stale before, WP/manual meta insert/update/delete, missing rows и duplicate-key races. Проверяются bytes/ledger и число мутаций.
3. Kill worker после первого поля и до ledger/COMMIT, lost COMMIT/HTTP response и рестарт БД: только atomic before-or-after, сохранённый receipt/status и reconciliation неизвестного исхода. Status не возвращает held receipt до commit или после rollback другой сессии, в том числе при исходном READ UNCOMMITTED.
4. Отказ MyISAM/mixed engines, неверной charset/strict mode/schema/index, чужой транзакции, triggers/drop-ins до мутаций. DB trigger visibility и запрет конкурирующего административного DDL обязательны.
5. Независимый public HTML, core theme и отдельная матрица Yoast/RankMath для title, description, H1 и ссылки; дубли и cache mismatch не дают verified. JSON-LD со сторонними SEO-плагинами остаётся manual до подтверждённой интеграции.
6. Gateway approval/ownership/execution envelope, конкурирующие rollback IDs, guard collision/NULL/cross-kind, rollback+guard+receipt при crash/lost COMMIT и запрет второго rollback после manual return to after.
7. Signed ZIP install/update, внешний trust bootstrap, tamper/traversal/unknown-key/missing-trust denials, ingress/TLS и сохранность dedup/guard при retention/decommission.

## Проверенные источники API
- [wpdb::query: reconnect/replay и query hooks](https://developer.wordpress.org/reference/classes/wpdb/query/).
- [wpdb::__get: доступ к текущему dbh](https://developer.wordpress.org/reference/classes/wpdb/__get/).
- [wpdb::prepare и identifier %i](https://developer.wordpress.org/reference/classes/wpdb/prepare/).
- [PHP mysqli prepared bind_param](https://www.php.net/manual/en/mysqli-stmt.bind-param.php).
- [MySQL InnoDB locking reads](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html).
- [MySQL transaction characteristics и запрет nested SET TRANSACTION](https://dev.mysql.com/doc/refman/8.4/en/set-transaction.html).
- [MySQL metadata locks](https://dev.mysql.com/doc/refman/8.4/en/metadata-locking.html).
- [WP raw metadata read вызывает maybe_unserialize](https://developer.wordpress.org/reference/functions/get_metadata_raw/).
- [wpdb::set_sql_mode и WordPress incompatible modes](https://developer.wordpress.org/reference/classes/wpdb/set_sql_mode/).
- [MySQL TRIGGERS metadata требует TRIGGER privilege](https://dev.mysql.com/doc/refman/8.4/en/information-schema-triggers-table.html).
