# yandex-takehome

Решение take-home для Яндекса: AI-агент для автоматической проверки PR,
назначенных на ревью в GitHub.

Агент получает PR (webhook или polling), ставит job в durable очередь,
клонирует head SHA, запускает OpenCode-агента в изолированном контейнере,
валидирует структурированный JSON и публикует ровно один `COMMENT` review
с inline-комментариями. Код не исполняется, права только на чтение.

## Что читать

- **Журнал сессии:** [`sessions/yandex-takehome-session.json`](sessions/yandex-takehome-session.json)
  — полный экспорт разработки (1731 сообщение). Замаскирован перед публикацией,
  список замен — в [`sessions/README.md`](sessions/README.md).
- **Архитектура:** [`docs/01-concept/architecture.md`](docs/01-concept/architecture.md)
  — восемь mermaid-схем: компоненты, поток PR → review, состояния job и run,
  границы B, публикация, отказы, наблюдаемость, retention.
- **Продукт:** [`reviewer/README.md`](reviewer/README.md) — запуск, конфигурация,
  runbook, архитектура.
- **Процесс и гейты:** [`docs/00-process/process.md`](docs/00-process/process.md)
- **Текущее состояние:** [`docs/00-process/state.yaml`](docs/00-process/state.yaml)
- **Исходное задание:** [`docs/00-process/brief.md`](docs/00-process/brief.md)
- **Навигация по документации:** [`docs/README.md`](docs/README.md)
- **Приёмка:** [`docs/07-verification/T-19.md`](docs/07-verification/T-19.md)

## Состояние

W1, W2 и W3 закрыты. `1344` теста с PostgreSQL, `ruff`/`mypy` чистые.

Приёмка spec: AC 24 covered + 1 partial, FR 20 covered + 1 partial + 1 deferred,
gap 0. Отложено с причинами: читаемость на пяти живых PR (FR-22), повторяемый
тест параллельности сабагентов, ротация PAT.

Подробности решений — [`docs/00-process/decision-log.md`](docs/00-process/decision-log.md)
(D-001…D-172).
