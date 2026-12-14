# Изолированная проверка WordPress

Из корня репозитория выполните `make e2e` или `.\scripts\project.ps1 e2e`. Команда подготовит временное окружение по `locks/management-test.txt`. [Требования к инструментам](../../docs/PLATFORM.md).

В уже подготовленном окружении Python 3.11 с теми же зависимостями доступен прямой запуск

```sh
python -u -B -m tests.e2e.hitl_browser --docker-context desktop-linux --plugin-revision HEAD
```

Для Linux Docker Engine укажите контекст `default`. Сценарий использует собственные БД, настоящий WordPress и подписанный плагин. Он проверяет публичный аудит, владение сайтом через HTTP, полный аудит страницы, создание предложения, согласование, публикацию, проверку страницы, откат, недельный отчёт и изоляцию очистки. Границы проверки описаны в [матрице требований](../../docs/TESTING.md).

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
