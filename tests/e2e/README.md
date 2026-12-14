# Изолированная проверка WordPress

В окружении Python 3.11 с зависимостями `locks/management-test.txt` из корня репозитория запустите

```sh
python -u -B -m tests.e2e.hitl_browser --docker-context desktop-linux --plugin-revision HEAD
```

Для Linux Docker Engine укажите контекст `default`. Сценарий использует собственные БД, настоящий WordPress и подписанный плагин. Он проверяет владение сайтом через HTTP, согласование, публикацию, проверку страницы, откат и изоляцию очистки. Границы проверки описаны в [матрице требований](../../docs/TESTING.md).

## Устаревший Extended E2E с mock-сервисами

Сценарий ниже использует общую конфигурацию dev. Не запускайте его на стенде с данными, staging или production. Для приёмки WordPress используйте изолированный сценарий выше.

Полный extended E2E поднимает dev-стек, mock WordPress на `localhost:8086` и Tilda adapter в mock-mode.

Запуск из корня проекта:

```powershell
.\tests\e2e\run_extended_e2e.ps1
```

Если образы уже собраны:

```powershell
.\tests\e2e\run_extended_e2e.ps1 -NoBuild
```

Чтобы оставить контейнеры после теста для демонстрации логов и ручной проверки:

```powershell
.\tests\e2e\run_extended_e2e.ps1 -KeepStack
```

Что проверяет сценарий:

- WordPress mock healthcheck и наличие тестового поста `e2e-seo-post`.
- HMAC PATCH через Client API Gateway и фактическое появление meta description в HTML WordPress mock.
- Запись applied deployment log в Client API Gateway.
- Tilda PATCH через Tilda adapter в mock-mode.
- Management Service optimization run.
- HITL endpoint через API Gateway.
- Public quick audit flow до статуса `completed`.
