# Этап 1: отчёт и расчёты, Coolify + Tailscale

Это конфигурация для будущей установки, не выполненный деплой. Автономное управление инвертором — отдельный следующий этап.

## Что запускается

- `api`: Python/FastAPI, слушает только `127.0.0.1:8080` в общем сетевом пространстве с Tailscale.
- `scheduler`: Rocketry обновляет цены. `SOLAX_CONTROL_ENABLED=0`; ни SOC, ни настройки SolaX не читаются и не записываются.
- `tailscale`: отдельный узел `solax-report`, userspace networking без privileged, NET_ADMIN и /dev/net/tun. Serve предоставляет HTTPS только внутри tailnet; Funnel выключен.
- `init-volumes`: один раз выставляет владельцев и права каталогов, затем завершается.

В Compose **нет опубликованных портов**. Для API не задавать публичный домен/роут Coolify. CDP 9222 не запускается и не публикуется. Chromium на этом этапе не нужен и в Python-образ не устанавливается.

CPU/RAM, размеры запросов и сложность расчётов не ограничиваются: пользователь явно исключил эти изменения из первого этапа. Риск тяжёлого запроса API остаётся; доступ должен быть только доверенным пользователям.

## Сборка и настройка в Coolify

Выбрать Docker Compose из Git, базовый каталог репозитория `/`, файл `compose.report.yaml`. Не выбирать корневой Dockerfile: он относится к Go. Python собирается через `python/Dockerfile` по `python/uv.lock`, без browser extra и без тестовых зависимостей.

Настроить переменные ресурса:

| Переменная | Значение |
| --- | --- |
| `TAILSCALE_AUTHKEY` | Секрет для присоединения нового узла с тегом `tag:solax-report` |
| `REPORT_ALLOWED_USERS` | Точные Tailscale login/email через запятую, без `*` |
| `TAILSCALE_HOSTNAME` | Необязательно, по умолчанию `solax-report` |

Не передавать в API/scheduler `SOLAX_USERNAME`, `SOLAX_PASSWORD`, CDP URL или профиль сессии. Ключ Tailscale получает только контейнер Tailscale. Runtime отчёта откажется запускаться с `SOLAX_CONTROL_ENABLED=1`; для API также обязателен непустой список разрешённых пользователей.

Наличие Tailscale на сервере Coolify не заменяет авторизацию отдельного узла этого Compose-стека. Его состояние сохраняется в собственном томе; `TS_AUTH_ONCE=true` предотвращает повторный вход при обычном рестарте. HTTPS/MagicDNS должны быть включены в tailnet.

## Доступ пользователей

Пример фрагмента политики Tailscale — заменить адрес владельца своим:

```json
{
  "tagOwners": {"tag:solax-report": ["owner@example.com"]},
  "grants": [{
    "src": ["owner@example.com"],
    "dst": ["tag:solax-report"],
    "ip": ["tcp:443"]
  }]
}
```

Не заменять этим фрагментом всю действующую политику. Проверить совокупность правил: узкое правило не отменяет уже существующий широкий доступ. Указать тех же пользователей в `REPORT_ALLOWED_USERS`.

API дополнительно проверяет `Tailscale-User-Login`, который добавляет Serve. Отсутствующий/чужой login получает 403; `/healthz` остаётся локальной проверкой без данных. Клиенты с service tags без пользовательской identity не получают доступ к отчёту. Этому заголовку можно доверять **только** при данной схеме с закрытым backend за Serve: не выставлять API напрямую на 0.0.0.0, host port или другой прокси, принимающий произвольные identity headers.

Доступ открывается по HTTPS-адресу нового узла из Tailscale admin console. Адрес существующего Coolify не меняется. Не включать Funnel и не создавать публичный домен для сервиса.

## Постоянные данные

| Том | Доступ | Назначение |
| --- | --- | --- |
| `report-state` | API + scheduler, uid/gid 10001, каталог 0700 | Цены, журнал, lock |
| `tailscale-state` | Только Tailscale, root, каталог 0700 | Identity узла и сертификаты |
| `chromium-profile` | Только initializer, uid/gid 10001, каталог 0700 | Отдельный приватный том, зарезервированный для второго этапа |

API и scheduler не монтируют Chromium profile. В нём пока нет сессии; браузер не запускается. Не удалять persistent volumes при обновлении ресурса. Не публиковать backups профиля/identity. Начальная подготовка меняет владельца корня тома, но не мигрирует рекурсивно старые файлы другого владельца.

## Проверки после будущей установки

1. Убедиться, что запущен именно Python-образ и процессы report-only; ошибка конфигурации с control=1 должна останавливать запуск.
2. Открыть отчёт с разрешённого Tailscale пользователя. Проверить отказ другому пользователю и клиенту без identity.
3. Проверить `/healthz`, загрузку цен, расчёт и демо. Успех `/healthz` не подтверждает свежесть Nord Pool.
4. Перезапустить API/scheduler: снимок должен сохраниться, Tailscale identity — остаться прежней. Проверить владельцев/права томов.
5. Проверить `docker inspect` на отсутствие host port bindings и отсутствие публичных Coolify proxy routes. С внешней машины без Tailscale доступ к приложению отсутствует. Это нельзя подтвердить одной проверкой Compose-файла.
6. Не запускать `just run` внутри контейнера. Для локальной разработки он теперь по умолчанию работает с control=0 и без Chromium. Явное control=1 требует `SOLAX_SERIAL` и относится ко второму этапу.

Настройки/доступ реального сервера в рамках подготовки кода не проверены. Известные ограничения управления из security handoff остаются для второго этапа.

## Проверки кода

```bash
cd python
python -m unittest tests.test_report_runtime tests.test_report_launcher -v
```

Compose можно проверить без запуска сервисов и без настоящих секретов:

```bash
TAILSCALE_AUTHKEY=config-check-only REPORT_ALLOWED_USERS=owner@example.test \
  docker compose -f compose.report.yaml config --quiet
```

Не сохранять вывод `docker compose config` с настоящими секретами в логи или Git. Для будущего оператора сборка — `docker compose -f compose.report.yaml build`; эта команда только собирает образы, не разворачивает стек.

Источники: [Tailscale Docker parameters](https://tailscale.com/docs/features/containers/docker/docker-params), [Tailscale Serve и identity headers](https://tailscale.com/docs/features/tailscale-serve), [Coolify Docker Compose](https://coolify.io/docs/applications/builds/docker-compose).
