# Session log (evidence)

`yandex-takehome-session.json` — экспорт полной сессии разработки проекта:
1731 сообщение, включая команды, результаты инструментов, отчёты сабагентов и
обсуждение решений. Приложен как evidence процесса.

Файл **замаскирован перед публикацией**: репозиторий публичный, а исходный
экспорт содержал рабочие значения внутренней инфраструктуры.

## Что было замаскировано

| Что | Заменено на | Вхождений |
|---|---|---|
| Рабочий ключ провайдера (значение `PROVIDER_API_KEY`) | `<PROVIDER_API_KEY>` | 5 |
| Внутренний host провайдера `alfagen.moscow.alfaintra.net` | `alfagen.example.internal` | 54 |
| Внутренний Confluence host | `confluence.example.internal` | 2 |
| Внутренний Jira host | `jira.example.internal` | 2 |
| Внутренний git host | `git.example.internal` | 10 |
| Внутренние registry hosts (`*.binary.*alfaintra.net`, `*.binary.alfabank.ru`) | `registry.example.internal` | 7 |
| Внутренний job-портал | `job.example.internal` | 1 |
| Внутренний IP провайдера | `<internal-ip>` | 7 |
| Корпоративные и личные email-адреса | `<redacted-email>` | 16 |

## Что не замаскировано и почему

- **Локальные пути** вида `/Users/boris/...` и `/private/var/folders/...` —
  не секреты; без них трассы команд теряют воспроизводимость.
- **`ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`** — тестовая заглушка из
  `reviewer/tests/test_output_safety.py`, не токен: 30 одинаковых символов,
  используется как фикстура для проверки блокировки секретов.
- **UUID прогонов** (`run_id`, `job_id`, `review_id`) — идентификаторы
  артефактов, публично доступных в PR #1/#2 этого репозитория.
- **Публичный GitHub-логин** автора и `*@users.noreply.github.com`.
- **Loopback-адреса** `127.0.0.1:<port>` — локальный стенд.
- **Примеры email** из тестов (`a@b.com`, `bob@example.com`,
  `*.example.invalid`).

## Проверка

Перед коммитом файл прогнан на:

- `ghp_` / `github_pat_` / `gho_` токены GitHub;
- `sk-` ключи, `AKIA` AWS-ключи;
- `-----BEGIN ... PRIVATE KEY-----`;
- `AUTHORIZATION: basic ...`, `Bearer ...`;
- корпоративные домены `*.alfaintra.net`, `*.alfabank.ru`;
- корпоративные и личные email-адреса;
- префикс рабочего ключа провайдера.

Результат: реальных секретов — 0. `GITHUB_PAT` в исходный экспорт не попадал
вообще (контракт `D-122`).

Исходный экспорт в репозиторий не коммитился.
