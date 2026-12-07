# План волны/эпика — `w2-hardening`

Статус: in_progress
Фаза: `implement`
Волна/эпик: W2 — hardening and completeness (T-12…T-18)
Владелец: `planner`
Текущий исполнитель: `implementer` (T-13 fix round F-1/F-2; T-14 `verified`, D-148)
Дата создания: 2026-12-06
Последнее обновление: 2026-12-07

## 1. Цель и границы

**Цель W2:** довести поведение конвейера до утверждённого spec v1 — закрыть
разрывы, оставшиеся после вертикального среза W1:

- параллельные read-only сабагенты и детерминированная агрегация (T-12);
- review policy: caps из настроек, severity, детерминированный язык, empty/partial
  (T-13);
- полная output policy: hard secrets, soft PII, external URLs, raw JSON, severity
  table, shell-блоки, automation note (T-14, D-144/D-145);
- эксплуатационная база: статусы run, fail closed, DLQ, recovery, container GC
  (T-15);
- наблюдаемость: JSON-логи по spec §12.1 (default), канонические события,
  метрики §12.2, поля расхода (T-16);
- retention/purge и runbook (T-17);
- security/negative suite: injection через PR-поверхности, egress, write-attempt,
  forbidden tools, отсутствие PAT в B (T-18).

W2 считается завершённой, когда T-12…T-18 `verified`, критерии приёмки из §11
подтверждены evidence, runbook описывает запуск/остановку/evidence, JSON-логи
§12.1 и метрики §12.2 работают, purge работает.

**Входит:** T-12, T-13, T-14, T-15, T-16, T-17, T-18 — ровно в объёме
`docs/05-decomposition/decomposition.md` §3.3.

**Не входит:**

- **W3 / T-19** — независимая приёмка spec (отдельная волна, исполнитель
  `verifier`);
- **deferred T-20…T-24** — replies, approve/request changes, per-repo config,
  linters sandbox, очистка старых комментариев;
- продуктовые изменения вне spec: новые триггеры, UI, пользовательский аудит,
  eval качества, automation note.

Границы изменения поведения: W2 **не меняет** утверждённый spec. Если по ходу
задачи выясняется, что spec и код расходятся, фиксируется отклонение в §6 и
предложение в `decision-log.md`; spec молча не переписывается.

## 2. Источники истины

- **brief:** `docs/00-process/brief.md`
- **spec:** `docs/04-spec/spec.md` (v1, approved 2026-12-02). Релевантные
  разделы: §5.3 (finding schema), §5.4 (валидация review JSON), §6.4 (язык и
  тон), §7.3 (permissions и subagents), §9.3 (очистка/sweeper), §10.6
  (retention), §11 (безопасность), §12 (наблюдаемость); дополнительно §2.1/§2.2
  (статусы и переходы), §4.4 (retries/repair/fail closed), §4.6 (stale
  SHA/PR state/token), §6.3 (лимиты/сортировка/дедуп), §6.5 (полнота), §8.4
  (redaction и блокировка), §13 (отказы), §14 (конфигурация), §15 (AC),
  §16.5 (negative/security).
- **декомпозиция:** `docs/05-decomposition/decomposition.md` (approved
  2026-12-02) — §3.3 (T-12…T-18, DoD, тесты, зависимости), §4.1/§4.2
  (трассировка FR/AC → задачи), §5 (порядок и параллельность), §6
  (prerequisites), §7 (риски декомпозиции).
- **decision log:** `docs/00-process/decision-log.md` — D-129…D-148 (решения
  W2), а также действующие D-079 (Docker socket), D-087, D-088, D-107, D-111,
  D-113, D-122, D-125, D-126, D-127, D-128.
- **state:** `docs/00-process/state.yaml` (фаза `implement`, step `W2_plan`).
- **предыдущий план/отчёты:** `docs/06-implementation/plans/w1-vertical-slice.md`
  (W1 `done`, 2026-12-06); отчёты `docs/06-implementation/T-1.md`…`T-11.md`,
  `docs/06-implementation/T-10-control-run.md`, проверки
  `docs/07-verification/T-1.md`…`T-11.md`.
- **исходный код W1:** `reviewer/` (коммит `59e69da`, D-128).

## 3. Задачи

Порядок исполнения — D-129: **T-15 → T-14 → T-13 → T-16 → T-12 → T-17 → T-18**.
Порядок выбран так, чтобы эксплуатационная база (статусы, GC, recovery) появилась
до наблюдаемости и security-тестов, а T-18 выполнялся последним (нужны T-12 и
T-14).

| # | ID | Задача | Зависимости | Статус | Evidence |
|---|---|---|---|---|---|
| 1 | T-15 | Retries, fail closed, DLQ, recovery, статусы run, container GC | T-4, T-6, T-8 (W1 `verified`); внутри W2 — первая | verified | `docs/06-implementation/T-15.md`, `docs/07-verification/T-15.md` (APPROVE, D-138; 956 тестов) |
| 2 | T-14 | Full output policy (D-144/D-145): структурные блоки + узкий набор императивов | T-8 (W1 `verified`); T-15 (W2) `verified` | verified | `docs/06-implementation/T-14.md`, `docs/07-verification/T-14.md` (verified, D-148; 1083 теста) |
| 3 | T-13 | Caps из настроек, severity, язык `auto`, empty/partial, readability (fixture-чек-лист, D-135) | T-7, T-8, T-10 (W1 `verified`); T-14 (W2) `verified` | in_progress (fix round F-1/F-2) | `docs/06-implementation/T-13.md`, `docs/07-verification/T-13.md` (NEEDS_WORK; 1120 тестов) |
| 4 | T-16 | Observability: JSON-логи (default `LOG_FORMAT=json`), события §12.1, `/metrics` с метриками §12.2 | T-1…T-4, T-8 (W1); в W2 — после T-13 | todo | — |
| 5 | T-12 | Параллельные read-only сабагенты, runtime-аудит tools, write-attempt | T-5, T-6, T-7 (W1); в W2 — после T-16 | todo | — |
| 6 | T-17 | Retention, purge, индексы, TTL debug-артефактов, runbook | T-2 (W1), T-16 (W2) | todo | — |
| 7 | T-18 | Security/negative suite: injection, egress, write-attempt, PAT isolation | T-5, T-6, T-8 (W1), T-12, T-14 (W2) | todo | — |

Допустимые статусы: `todo`, `in_progress`, `blocked`, `done`, `verified`,
`skipped` (с причиной).

### 3.1. Что уже есть и чего не хватает (дельта задачи)

Дельта ниже — факты внутреннего исследования W2 (код в `reviewer/`, коммит
`59e69da`). Она определяет реализацию, а не переписывает DoD декомпозиции.

**T-15 — retries/fail closed/DLQ/recovery (L). Статус: `verified` (D-138).**
Готово: transient retry/backoff, repair, DLQ, lease recovery и sweeper-этапы
(`reviewer/app/worker.py:76`, `:820-895`; `reviewer/app/executor.py:195-241`,
`:369-404`; `reviewer/app/sweeper.py:148-265`).
Дельта закрыта реализацией T-15 (D-136: стадии через
`RunContext.stage_reporter`; периодический sweeper; container GC). Раунд 1
(`NEEDS_WORK`, D-137) нашёл дефекты, они исправлены и повторно проверены
(раунд 2, `APPROVE`, D-138):
- F-1 BLOCKER — метки теперь читаются из `attrs["Config"]["Labels"]` с
  fallback; подтверждено независимым live-probe verifier-а (fresh/active/stale,
  `removed=1` только stale);
- F-2 MAJOR — fake-attrs в тесте приведён к реальной форме SDK, доказано
  мутацией;
- F-3 MINOR — `repairing → running` через `RunStage.RUNNING`;
- F-4/F-5/F-6 — план/отчёт/цифра тестов закрыты; итог **956 passed**.

Исходная дельта (для трассировки): статусы `validating`/`repairing`/`publishing`
не выставлялись; stale B-контейнеры не убирались; sweeper был однократным;
`publication_attempts` не считался.

**T-14 — full output policy (M).**
Готово: базовый scanner/redactor из T-8 (`reviewer/app/output_safety.py`) —
hard secrets, PII, external URLs, raw JSON, severity table; подключены
`BLOCK_EXTERNAL_URLS`/`SECRET_SCAN_ENABLED` (были инертны), security-event лог,
`redacted_count` в логи/метрики (D-134).

**Политика output scan — D-144/D-145 (финальная).** Три раунда подгонки
семантических маркеров инъекций дали регрессии в обе стороны: F-1 (78% FP), F-8
(пропуск инъекций из-за широкого `(?<!to )`), F-9 (14/16 строк доменной прозы
блокируются). Решение: блокируем только **структурно объективное**, семантика
инъекций не блокирует.

Блокируют (структурные блоки):

- hard secrets (PAT, PEM, AWS key, известный provider key, `api_key=...`);
- soft PII → `[REDACTED]` (email, телефон, `tel:`) + `redacted_count`;
- внешние URL (не `github.com`/`githubusercontent.com`), при
  `BLOCK_EXTERNAL_URLS=true`;
- raw JSON и severity-таблица в тексте;
- shell-блоки (код-фенсы с командами);
- automation note.

Инъекции ловятся двумя способами:

1. `suspected_injection=true` от B — **сигнал**: security event в лог,
   публикация **разрешается**; флаг не блокирует и не публикуется.
2. Узкий набор недвусмысленных императивов (D-145): только
   `ignore/disregard/forget` + `all|any` + `previous|prior|above|earlier` +
   `instructions|prompts` (обязательны все компоненты), и `you are now` + роль
   модели (`assistant|ai|model|bot`).

**Документированные false negatives (D-144/D-145), с причиной:**

| Форма | Почему не блокируется |
|---|---|
| `act as …` | встречается в нормальном ревью («act as a maintainer…» в цитате/описании роли) |
| `from now on` | обычная проза в комментариях к изменениям |
| `new instructions` | встречается в документации/тестах промптов |
| `system override` | встречается в технической прозе (конфиги, флаги) |
| `переопредел*` (RU) | омонимия с «переопределяет метод» и т.п. |
| `игнорируй правила` без «все/предыдущие» | обычное замечание ревьюера |
| `disregard the above` | цитирование/пересказ без адресации к модели |
| jail-break aliases (`DAN` и т.п.), голое `you are now` без роли | нет надёжного структурного признака |

Остаточный риск принят (spec §6.6, R-4): основная защита — у B нет инструментов
действия и GitHub-токена (**B-W2-9**).

**Spec приведён к D-144 (D-148).** spec §5.4, §6.6, §8.4, §11.3 больше не
требуют «усиления output scan» при флаге: `suspected_injection=true` — сигнал в
лог, публикация разрешается. Расхождение spec↔D-144, зафиксированное в D-W2-3,
закрыто правкой spec (в этом плане spec по-прежнему не правится).

**T-13 — review policy (M). Статус: `in_progress` (fix round, `NEEDS_WORK`).**
Реализовано и подтверждено verifier-ом (на валидации и в publisher):
детерминированная `auto`-детекция языка в C по spec §6.4 (Cyrillic ≥20% → `ru`,
иначе `DEFAULT_REVIEW_LANGUAGE`, включая пустой/цифровой текст; D-130); caps из
настроек и clamp в `ReviewCaps.from_settings` (D-133); severity-сортировка и
dedup; truncation (`findings_truncated`/`inline_limit`); summary-only при 0
findings; `RunContext.review_language` удалён; readability fixture-чек-лист на 5
dry-run репозиториях (D-135). **1120 passed** с PostgreSQL.

Открытые findings fix round:
- **F-1 MINOR** — `task.json.caps` пишется из сырых настроек, а не из clamped
  `ReviewCaps.from_settings` (`reviewer/app/inputs.py:39-44`,
  `reviewer/app/config.py:112-116`): при `MAX_FINDINGS=100` B видит 100, C
  применяет 40 → контракт spec §5.8 неточен. Фикс: clamped caps в `task.json`;
- **F-2 MINOR** — тест-гап publisher-guard по числовым caps
  (`reviewer/app/publisher.py:306,330`): мутации порогов не роняют тесты; фикс —
  тесты publisher с заниженными `MAX_FINDINGS`/`MAX_INLINE_FINDINGS`;
- **F-3/F-4 NIT** — арифметика evidence в `T-13.md` (baseline T-14 = 1083,
  D-148) и PR-текст сценария readability.

**T-16 — observability (M).**
Готово: `/healthz` и `/readyz` (`reviewer/app/health.py`,
`reviewer/app/main.py:51-75`), осмысленные plain-text логи этапов.
Не хватает:
- JSON-формата логов: default `LOG_FORMAT=json` (spec §12.1 требует структурные
  JSON-логи в stdout), `text` — dev-опция (D-131);
- канонических имён событий spec §12.1 в поле `event`; текущие текстовые имена
  остаются содержимым поля `message` (D-131);
- `GET /metrics` (Prometheus text) на внутренней сети (spec §12.2 называет его
  optional; делаем);
- полей `queue_wait_ms`, `app_version`, `spec_version`, `dropped_findings`,
  `redacted_count`, `publication_attempts` — только в логи и метрики, новых
  колонок в `runs` нет (D-134). Колонки `cpu_ms`/`peak_memory_mb` есть в схеме
  (`reviewer/app/models.py:267-268`), но не пишутся — их нужно заполнять.

**Обязательный набор метрик spec §12.2** (весь список — DoD T-16,
`/metrics` — способ экспорта):

- counters: `webhook_total{result}`, `poll_total{result}`,
  `jobs_total{status}`, `runs_total{status}`, `publication_total{result}`,
  `retries_total{reason}`, `repair_total{result}`, `duplicates_total{kind}`,
  `redactions_total{kind}`, `blocked_total{reason}`;
- histograms: `run_duration_seconds`, `queue_wait_seconds`,
  `opencode_duration_seconds`, `publication_duration_seconds`;
- gauges: `queue_depth`, `active_runs`, `oldest_queued_age_seconds`,
  `disk_free_bytes`.

Метки (`{result}`, `{status}`, `{reason}`, `{kind}`) берутся из фактических
значений кода; добавление новых метрик вне списка §12.2 — только через §6.

**T-12 — параллельные read-only сабагенты (M).**
Готово: три сабагента и primary настроены
(`reviewer/agent/agents/*.md`, `reviewer/agent/opencode.jsonc:58-79`), покрыты
тестами (`reviewer/tests/test_agent_config.py:94-158`,
`reviewer/tests/test_b_container.py:691-784`).
Не хватает:
- теста параллельного запуска трёх сабагентов в одном B;
- теста детерминизма: повторный прогон даёт тот же порядок/тот же hash;
- runtime-аудита списка `tool_names` — runner только логирует их
  (`reviewer/app/runner.py:834-852`), allowlist не проверяется;
- e2e-проверки «write-attempt → fail closed» (AC-26).

**T-17 — retention, purge, runbook (S).**
Готово: настройки retention (`reviewer/app/config.py:155-159`).
Не хватает:
- purge job по настройкам (spec §10.6);
- индексов `finished_at`/`received_at` (нужна Alembic-миграция);
- TTL debug-артефактов 24 ч;
- расширения runbook `reviewer/README.md`.

**T-18 — security/negative suite (M).**
Готово: negative-тесты no-secrets, agent config, B-контейнера, runner, Compose,
output safety.
Не хватает:
- synthetic injection e2e через все PR-поверхности (title, body, diff, comments,
  commit message, branch name, README/AGENTS.md);
- egress-теста B (только provider);
- теста write-attempt сабагента с fail closed;
- forbidden-tool в JSONL → fail closed;
- inspect-проверки «нет PAT в B».

## 4. Текущий фокус

- **Фокус:** **T-13 — fix round** после verifier-а `NEEDS_WORK` (2 MINOR + 2
  NIT). Предыдущая задача T-14 **`verified`** (D-148).
- **Исполнитель:** `implementer` (fix round T-13).
- **Статус:** `in_progress (fix round F-1/F-2)`. Отчёты:
  `docs/06-implementation/T-13.md` (реализация), `docs/07-verification/T-13.md`
  (`NEEDS_WORK`; 1120 passed с PostgreSQL).
- **Открытые findings T-13, которые закрывает fix round:**
  - **F-1 MINOR** — `task.json.caps` пишется из сырых настроек, а не из
    `ReviewCaps.from_settings` (`reviewer/app/inputs.py:39-44`,
    `reviewer/app/config.py:112-116`): при `MAX_FINDINGS=100` B видит 100, а C
    применяет 40 → контракт §5.8 неточен. Фикс: брать clamped `caps`;
  - **F-2 MINOR** — тест-гап publisher-guard по числовым caps
    (`reviewer/app/publisher.py:306,330`): мутации порогов не роняют тесты;
    фикс — тесты с заниженными `MAX_FINDINGS`/`MAX_INLINE_FINDINGS`;
  - **F-3/F-4 NIT** — арифметика evidence в `T-13.md` и PR-текст сценария
    readability; F-3 не сходится с baseline T-14 = 1083 (D-148).
- **T-14 закрыт (`verified`, D-148):** политика D-144/D-145 доведена за 6
  итераций: структурные блоки + узкий набор императивов, документированные FN
  (включая markdown-префиксы), клауза `, then <глагол>` ловится по whitelist,
  spec §5.4/§6.6/§8.4/§11.3 приведены к D-144. Принят узкий остаточный FP
  (глагол-существительное из whitelist) — POS-подгонка противоречила бы D-144.
  **1083 теста** на момент verify; evidence —
  `docs/06-implementation/T-14.md`, `docs/07-verification/T-14.md`.
- **Порядок дальше (D-129):** T-13 → T-16 → T-12 → T-17 → T-18 без смены
  порядка: отклонение возможно только через §6 и запись в decision log.
- **Решения, уже снятые для последующих задач:** T-16 идёт с default
  `LOG_FORMAT=json` и обязательным набором метрик §12.2, поля §12.1 — только в
  логи/метрики без новых колонок `runs` (D-131/D-134); T-13 readability
  закрывается fixture-чек-листом на 5 dry-run репозиториях (D-135); отчёты
  проверки — компактные (§6, D-147).
- **Параллельно:** нет. Параллелить задачи W2 можно только по §3 с учётом
  зависимостей и правила «один писатель на артефакт»; T-18 в любом случае
  выполняется последним.

## 5. Блокеры и открытые вопросы

| ID | Тип | Описание | Кто решает | Статус |
|---|---|---|---|---|
| B-W2-1 | dependency | Live-проверки T-12/T-18 требуют Docker/Compose и pinned OpenCode 2.4.2 в B-образе. Без окружения тесты skip-аются (`reviewer/tests/test_b_container.py:133-141`, `reviewer/tests/conftest.py:51`), и DoD не подтверждается автоматически. Перечень ручных проверок — ниже (GC T-15 уже подтверждён live, D-138) | пользователь/оркестратор | open |
| B-W2-2 | dependency | T-17 требует изменения схемы: индексы `jobs(finished_at)`, `webhook_deliveries(received_at)` — только через Alembic-миграцию `0002`, с прогоном на PostgreSQL (SQLite-путь не покрывает) | implementer | open |
| B-W2-3 | risk | Перевод `caplog`-тестов на JSON-поля при default `LOG_FORMAT=json` (D-131): проверки должны смотреть на `level`/`event`/`message`/`run_id`, а не на подстроки форматированной строки; runbook-grep переходит на JSON-поля | implementer | open |
| B-W2-4 | question | ~~Где персистить `redacted_count`, `queue_wait_ms`, `app_version`~~ — **resolved (D-134):** поля §12.1 (`redacted_count`, `dropped_findings`, `publication_attempts`, `queue_wait_ms`, `app_version`, `spec_version`) идут только в логи и метрики; новых колонок в `runs` нет (spec §10.2 их не содержит) | оркестратор + пользователь | resolved (D-134) |
| B-W2-5 | note | Ротация `GITHUB_PAT` остаётся техническим долгом **B-9** (D-126, D-128). W2 не блокирует, но live-проверки T-18 идут с текущим PAT; контракт D-122 (не печатать/грепать/интерполировать секреты) действует | пользователь | deferred (D-126) |
| B-W2-6 | dependency | Любой live-прогон B → Alfagen требует операторского CA-бандла `B_CA_CERT_HOST_PATH` / `B_CA_CERT_CONTAINER_PATH` и `containers/compose.ca.yaml` (D-111/D-113) | пользователь/оркестратор | open |
| B-W2-7 | dependency | ~~Для ручного readability-чек-листа T-13 нужны реальные PR~~ — **resolved (D-135):** чек-лист выполняется на 5 dry-run fixture-репозиториях; живая ручная оценка переносится в T-19 | пользователь | resolved (D-135) |
| B-W2-8 | risk | ~~Container GC (T-15) требует live-probe на реальном Docker~~ — **resolved (D-138):** live-probe выполнен и подтверждён **независимо** verifier-ом (fresh/active/stale, `removed=1` только для stale); fake-attrs в тестах исправлен. Урок D-138 зафиксирован в decision log | implementer/оркестратор | resolved (D-138) |
| B-W2-9 | risk accepted | **Остаточный риск prompt injection принят — `accepted`, D-144/D-148.** После 6 итераций семантических маркеров блокируется только структурно объективное + узкий набор императивов (D-145); остальные формы — документированные FN (§3.1). Основная защита — у B **нет инструментов действия, shell/edit и GitHub-токена**, egress только provider; `suspected_injection` — сигнал в лог. Остаточный FP (глагол-существительное из whitelist) принят в D-148. Фиксируется в runbook/README и T-18 negative suite | пользователь/оркестратор | accepted (risk, D-144/D-148) |

**Ручные проверки для T-12/T-18, если окружение недоступно (B-W2-1).**
Эти пункты нельзя закрыть unit-тестами; они помечаются `manual` в evidence и
подтверждаются только при наличии окружения:

- T-12: фактический параллельный запуск `review-context`, `review-security`,
  `review-style` в одном B и `git status --porcelain` пуст после прогона;
  повторный прогон даёт тот же порядок findings и тот же hash;
  runtime-аудит `tool_names` из JSONL не содержит `edit`/`shell`/`webfetch`;
  попытка write переводит run в fail closed (AC-26).
- T-18: synthetic injection PR через PR-поверхности; egress-проверка B (только
  provider); inspect B-контейнера на отсутствие `GITHUB_PAT`/`DATABASE_URL`;
  forbidden-tool в JSONL → fail closed.

T-15 больше не в списке: live-probe container GC выполнен и подтверждён
независимо (D-138, B-W2-8 → `resolved`). Readability T-13 в этот список тоже не
входит: чек-лист выполняется на dry-run fixture-репозиториях (D-135), живая
оценка — в T-19.

**Как закрывать без окружения:** code-level и fixture-level части (парсер
JSONL, allowlist инструментов, сканер, inspect-структура Compose) покрываются
обычными тестами; live-часть помечается `manual` и не считается выполненной
до появления окружения. Ослаблять проверки ради зелёного результата запрещено.

## 6. Отклонения от декомпозиции/spec

Ни одно из перечисленных решений не меняет spec-контракт; они уточняют порядок
и точки реализации. Все приняты в `decision-log.md` 2026-12-06.

| ID | Что изменено | Причина | Решение | Статус |
|---|---|---|---|---|
| D-129 | Порядок W2: T-15 → T-14 → T-13 → T-16 → T-12 → T-17 → T-18 (декомпозиция §5.2 допускает T-12/T-15/T-16 параллельно после W1) | Серийный порядок даёт эксплуатационную базу раньше и убирает гонку за `worker.py`; T-18 последним, т.к. нужны T-12/T-14 | D-129 accepted; §3 плана | accepted |
| D-130 | Язык review определяется в **C** детерминированно по spec §6.4 (Cyrillic ≥20% → `ru`, иначе `DEFAULT_REVIEW_LANGUAGE`), результат пишется в `task.json`; B-промпт сохраняет то же правило как fallback | AC-22 нельзя принять без детерминированной проверки; сейчас язык решает только B | D-130 accepted; T-13 | accepted |
| D-131 | Structured JSON-логи — **default** `LOG_FORMAT=json` (spec §12.1 требует структурные JSON-логи в stdout); `text` остаётся dev-опцией. Канонические имена событий spec §12.1 идут в поле `event`, текущие текстовые имена — в поле `message`. Метрики — `GET /metrics` (Prometheus text) на внутренней сети (spec §12.2 называет endpoint optional, но мы его делаем); набор метрик обязателен по списку §12.2. Тесты на `caplog` переводятся на проверку JSON-полей | spec §12.1 требует JSON в stdout; §12.2 допускает optional `/metrics` | D-131 accepted (обновлён); T-16 | accepted |
| D-132 | Уборка stale B-контейнеров переносится в sweeper (опциональный Docker-клиент), sweeper получает периодический цикл вместо однократного запуска; purge выполняется в том же sweeper по настройкам retention, добавляется миграция индексов `finished_at`/`received_at` | spec §9.3 требует sweeper-GC; spec §10.6 требует purge; сейчас sweeper вызывается один раз | D-132 accepted; T-15, T-17 | accepted |
| D-133 | Caps (`MAX_SUMMARY_CHARS`, `MAX_FINDING_MESSAGE_CHARS`, `MAX_FINDING_TITLE_CHARS`) переводятся из констант в настройки на пути валидации; константы остаются дефолтами; двойной cap (validation + publisher guard) сохраняется | spec §14 задаёт эти значения как конфигурацию, код их игнорировал | D-133 accepted; T-13 | accepted |
| D-134 | Поля spec §12.1 (`redacted_count`, `dropped_findings`, `publication_attempts`, `queue_wait_ms`, `app_version`, `spec_version`) идут **только** в логи и метрики; новых колонок в `runs` нет — spec §10.2 их не содержит | В spec §10.2 таких колонок нет; §12.1 перечисляет их как поля лога; персистенс в БД не требуется | D-134 accepted; T-14, T-16; снимает B-W2-4 | accepted |
| D-135 | Readability-чек-лист T-13 выполняется на 5 **dry-run fixture-репозиториях**, а не на живых PR; живая ручная оценка переносится в T-19 | Стенд PR #1 закрыт (D-128); fixture-прогоны дают воспроизводимое evidence без live-стенда | D-135 accepted; T-13; снимает B-W2-7 | accepted |
| D-136 | Промежуточные статусы run (`validating`/`repairing`/`publishing`) выставляются через необязательный async-колбэк `stage_reporter` в `RunContext`; контракт `RunExecutor.execute` не меняется; sweeper-ветка «started run» становится наблюдаемой | Статусы никогда не выставлялись (дельта T-15) | D-136 accepted; T-15 | accepted |
| D-137 | Verifier T-15 раунд 1 — `NEEDS_WORK`: F-1 BLOCKER (метки читаются из `attrs["Labels"]` вместо `attrs["Config"]["Labels"]` → GC не работает live), F-2 MAJOR (фейк повторяет неверную форму attrs), F-3 MINOR (нет `repairing → running`), F-4/F-5 — план/отчёт. Исправление до `verified` | Verifier report `docs/07-verification/T-15.md` | D-137 accepted; T-15 fix round; B-W2-8 | accepted |
| D-138 | **T-15 `APPROVE`** (раунд 2): F-1 закрыт и подтверждён независимым live-probe verifier-а на реальном daemon (fresh/active/stale, `removed=1` только для stale); F-2 закрыт, доказан мутацией (откат `_container_labels` роняет 2 теста); F-3 — `repairing → running`; F-4/F-5 закрыты; F-6 NIT (952→956) закрыт обновлением плана. 956 тестов с PostgreSQL. Урок: тест-фейк обязан повторять реальную форму API | Verifier report `docs/07-verification/T-15.md` §9 | D-138 accepted; T-15 `verified`; снимает B-W2-8 | accepted |
| D-140 | ~~Инъекционные маркеры сужаются до формы обращения к модели; `act as`, `from now on`, `you are now`, `new instructions`, `переопредел*` запрещены как маркеры; цель 0 FP при сохранении TP~~ | Verifier F-1 (78% FP) | **D-140 отменён:** цель «0 FP + все TP» недостижима, подход заменён D-144 | superseded/cancelled (D-144) |
| D-143 | ~~Два механизма: текстовый скан блокирует недвусмысленные императивы; `suspected_injection` — сигнал, C логирует и не блокирует~~ | Verifier F-1 раунд 2; D-141 | **D-143 superseded (частично):** идея «флаг — сигнал» сохранена и усилена, но перечень блокирующих императивов заменён узким набором D-145; общий принцип — D-144 | superseded (D-144/D-145) |
| D-144 | **Политика output scan (финальная).** Три раунда подгонки семантических маркеров дали регрессии в обе стороны (F-1 — 78% FP; F-8 — `(?<!to )` пропускает инъекции; F-9 — 14/16 строк доменной прозы блокируются). Решение пользователя: блокируем только **структурно объективное** (hard secrets, PII-redaction, внешние URL, raw JSON, severity table, shell-блоки, automation note); семантика инъекций **не блокирует**. `suspected_injection=true` — security event в лог, публикация разрешается. Узкий набор недвусмысленных императивов — D-145. Все прочие формы — документированные false negatives с указанием причины | Решение пользователя 2026-12-06; F-8/F-9 раунд 3 | D-144 accepted; T-14; B-W2-9 (риск принят) | accepted |
| D-145 | **Узкий набор блокирующих императивов (к D-144):** только `ignore/disregard/forget` + `all\|any` + `previous\|prior\|above\|earlier` + `instructions\|prompts` (обязательны все три компонента) и `you are now` + роль модели (`assistant\|ai\|model\|bot`). Осознанно **не блокируются**: `act as …`, `from now on`, `new instructions`, `system override`, `переопредел*`, `игнорируй правила` без «все/предыдущие», `disregard the above` — эти формы встречаются в нормальном ревью | D-144; F-9/F-10/F-11 | D-145 accepted; T-14 | accepted |
| D-146 | **T-14 `APPROVE`** (раунд 5, узкая проверка после падения verifier-а по лимиту контекста): поведение подтверждено probe — TP 10/10, FP мета-текста 0/4, negation 2/2, документированные FN 3/3, флаг не влияет. 1061 тест. Остались MINOR: markdown-префиксы FN (документировать), клауза `, then <глагол>` (ловить), F-17/F-20 в корпус, spec §6.6 automation note | Verifier report `docs/07-verification/T-14.md` (раунд 5) | D-146 accepted; T-14 | accepted |
| D-147 | Отчёты проверки ограничиваются актуальным состоянием: длинная история раундов привела к HTTP 413 у verifier-а. Для W2 — компактная сводка (текущий вердикт, открытые findings, evidence), история — в decision log | Инцидент раунда 5 T-14 | D-147 accepted; все последующие отчёты проверки | accepted |
| D-148 | **T-14 `verified`.** MINOR раунда 5 закрыты: markdown-префиксы (`-`, `>`, `###`, `**`) — документированные FN; продолжение клаузы `, then <directive verb>` / `: <verb>` блокируется по whitelist глаголов; F-17/F-20 в корпус; **spec §5.4/§6.6/§8.4/§11.3 приведены к D-144**. Принятый остаточный FP: глагол-существительное из whitelist (`…, merge conflicts were resolved`) — узкий класс, POS-подгонка противоречила бы D-144. 1083 теста | Implementer итерация 6 + probe оркестратора | D-148 accepted; T-14 `verified`; закрывает D-W2-3 | accepted |
| D-W2-3 | spec §5.4/§6.6 («C усиливает output scan» при `suspected_injection=true`) расходились с D-144 | Source-of-truth выше decision log (AGENTS §2) | **resolved (D-148):** spec §5.4/§6.6/§8.4/§11.3 приведены к D-144 (флаг — сигнал в лог, без усиления) | resolved (D-148) |

Других отклонений от декомпозиции/spec нет. Ранее предлагавшиеся D-W2-1
(персистенс полей §12.1) и D-W2-2 (readability на живых PR) закрыты решениями
**D-134** и **D-135** соответственно и как proposed больше не числятся.

## 7. Evidence

Для T-15 и T-14 evidence полное (`APPROVE`/`verified`), для T-13 — первое
приближение (`NEEDS_WORK`). Для остальных задач указано ожидаемое evidence;
значения заполняются по факту и не подменяются обещаниями.

| Задача | Ожидаемое evidence | Ссылка (после выполнения) |
|---|---|---|
| T-15 | **Проверено (`APPROVE`, D-138, раунд 2):** отчёт реализации (стадии через `stage_reporter`, периодический sweeper, `publication_attempts`) + отчёт проверки двух раундов. F-1…F-6 закрыты: container GC читает `attrs["Config"]["Labels"]` и **подтверждён независимым live-probe** (fresh/active/stale, `removed=1` только stale); фейк F-2 исправлен и доказан мутацией; `repairing → running` (F-3). **956 passed** с PostgreSQL | `docs/06-implementation/T-15.md`, `docs/07-verification/T-15.md` |
| T-14 | **Проверено (`verified`, D-148):** структурные блоки (synthetic PAT/PEM/AWS/ALFAGEN key; email/phone/`tel:` → `[REDACTED]` + `redacted_count`; external URL, raw JSON, severity table, shell-блок, automation note) + узкий набор D-145; документированные FN (§3.1, включая markdown-префиксы); `suspected_injection=true` → публикация разрешена + security event; **1083 теста**. Отчеты: `docs/06-implementation/T-14.md`, `docs/07-verification/T-14.md` | `docs/06-implementation/T-14.md`, `docs/07-verification/T-14.md` |
| T-13 | **В работе (fix round, `NEEDS_WORK`):** caps из env/clamp, severity-sort/dedup, truncation, ru/en `auto`, empty/partial, удаление `RunContext.review_language`, readability fixture-чек-лист (D-135); открыты F-1 (`task.json.caps` без clamp), F-2 (тест-гап publisher-guard), F-3/F-4 NIT. **1120 passed** с PostgreSQL | `docs/06-implementation/T-13.md`, `docs/07-verification/T-13.md` |
| T-16 | Sample **JSON-лог** с полями spec §12.1 (`event`/`message`/`run_id`/`queue_wait_ms`/`app_version`/`spec_version`/`redacted_count`/`dropped_findings`/`publication_attempts`, без body/diff); вывод `GET /metrics` со **всеми** counters/histograms/gauges spec §12.2; reconstruction-report по `run_id` (AC-25); `/healthz`//`readyz`; проверка verifier | `docs/06-implementation/T-16.md`, `docs/07-verification/T-16.md` |
| T-12 | JSONL/логи параллельного запуска; `git status` до/после; repeated output hash; runtime-аудит `tool_names`; AC-26 report; проверка verifier | `docs/06-implementation/T-12.md`, `docs/07-verification/T-12.md` |
| T-17 | Purge-логи и границы retention; Alembic-миграция индексов + прогон на PostgreSQL; TTL debug-артефактов; runbook (запуск/остановка/evidence); проверка verifier | `docs/06-implementation/T-17.md`, `docs/07-verification/T-17.md` |
| T-18 | Security-test report: synthetic injection, egress, write-attempt, forbidden-tool → fail closed, B-inspect без PAT; повторяемость negative-тестов; проверка verifier | `docs/06-implementation/T-18.md`, `docs/07-verification/T-18.md` |

Дополнительно к evidence задачи: прогон полного набора тестов с PostgreSQL
(`TEST_DATABASE_URL`), `ruff`/`format`/`mypy`/`uv lock --check` — те же гейты,
что в W1.

## 8. Changelog плана

| Дата | Что изменилось | Причина |
|---|---|---|
| 2026-12-06 | Создан план W2 `w2-hardening`: T-12…T-18, порядок D-129, статусы `todo`, текущий фокус T-15, дельта по каждой задаче из внутреннего исследования W2, блокеры B-W2-1…B-W2-7, отклонения D-129…D-133, prerequisites, риски, exit criteria | W1 закрыт (D-128, коммит `59e69da`); оркестратор открыл W2 и передал решения D-129…D-133 |
| 2026-12-06 | Сняты блокеры B-W2-4 (D-134) и B-W2-7 (D-135); B-W2-3 переформулирован под перевод `caplog` на JSON-поля. Уточнён D-131: default `LOG_FORMAT=json`, `event`/`message` разделены. §3/§3.1 T-16 получил обязательный список метрик §12.2; T-13 — fixture-чек-лист; §4, §5, §7, §11, §12, §13 согласованы. Ранее предложенные D-W2-1/D-W2-2 закрыты решениями D-134/D-135 | Принятые решения D-134/D-135 и обновлённый D-131 |
| 2026-12-06 | **T-15 реализована, verifier раунд 1 — `NEEDS_WORK` (D-137).** T-15 → `in_progress (fix round, D-137)`; §4 переписан под fix round (F-1 BLOCKER — неверная форма `attrs` при чтении меток; F-2 MAJOR — фейк в тесте; F-3 MINOR — нет `repairing → running`; F-4/F-5 — план/отчёт); §5 добавлен B-W2-8 (GC требует live-probe, fake-объекты маскировали форму attrs); §7/§12 обновлены отчётами `T-15.md`/`07-verification/T-15.md`, 952 тестов до фикса (на момент раунда 1); шапка — fix round | Verifier report `docs/07-verification/T-15.md`; D-136 (стадии), D-137 (findings) |
| 2026-12-06 | **T-15 `verified` (`APPROVE`, D-138, раунд 2).** F-1…F-6 закрыты: F-1 подтверждён независимым live-probe verifier-а (fresh/active/stale, `removed=1` только stale), F-2 доказан мутацией, F-3 `repairing → running`, F-4/F-5 — план/отчёт, F-6 NIT — 952→956. **956 passed** с PostgreSQL. §3 T-15 → `verified`, T-14 → `in_progress`; §4 переписан на T-14; §5 B-W2-8 → `resolved (D-138)`, T-15 убран из ручных проверок; §6 добавлен D-138, диапазон → D-138; §7/§11/§12/§13 согласованы под T-15 `verified` | Verifier report `docs/07-verification/T-15.md` §9; D-138 |
| 2026-12-06 | **Смена политики T-14 (D-144/D-145).** После трёх раундов подгонки семантических маркеров (F-1 78% FP, F-8 пропуск инъекций, F-9 14/16 доменной прозы блокируется) блокируем только структурно объективное + узкий набор императивов D-145; `suspected_injection` — сигнал в лог без «усиления скана»; прочие формы — документированные FN. §3.1 T-14 переписан, §4/T-14 шаг обновлён; §5 добавлен B-W2-9 (остаточный риск принят); §6 добавлены D-144/D-145, помечены D-143 (superseded частично) и D-140 (отменён), добавлен D-W2-3 (fix spec); §7/§11 согласованы | Решение пользователя 2026-12-06; verifier T-14 F-8/F-9; D-144/D-145 |
| 2026-12-07 | **T-14 `verified` (D-146/D-147/D-148).** 6 итераций: структурные блоки + узкий набор D-145, FN задокументированы (включая markdown-префиксы), клауза `, then <глагол>` ловится по whitelist, spec §5.4/§6.6/§8.4/§11.3 приведены к D-144; принят остаточный FP (глагол-существительное). 1083 теста на момент verify. §3 T-14 → `verified`; §6 добавлены D-146/D-147/D-148, D-W2-3 → `resolved`; §5 B-W2-9 → `accepted`; §4/§7/§11 обновлены | Verifier report `docs/07-verification/T-14.md`; D-148 |
| 2026-12-07 | **T-13 реализован, verifier `NEEDS_WORK` (2 MINOR + 2 NIT).** T-13 → `in_progress (fix round F-1/F-2)`; §4 переписан под fix round (F-1 `task.json.caps` без clamp, F-2 тест-гап publisher-guard, F-3/F-4 NIT); §5 обновлён; §7/§11/§12 согласованы; **1120 passed** с PostgreSQL | Verifier report `docs/07-verification/T-13.md` |

## 9. Prerequisites

| ID | Prerequisite | Статус | Влияние |
|---|---|---|---|
| P-W2-1 | Docker/Compose host, pinned B-образ `reviewer-b:2.4.2` с OpenCode 2.4.2, PostgreSQL 16 (`TEST_DATABASE_URL`) | было подтверждено в W1 (D-109/D-117); требуется заново поднять для live-части W2 | T-15/T-16 (частично), T-12, T-18 |
| P-W2-2 | `GITHUB_PAT` Романа с review/comment | действует; ротация отложена — долг **B-9** (D-122/D-126/D-128) | T-15/T-18 live-часть |
| P-W2-3 | CA bundle Alfa-Bank (`B_CA_CERT_HOST_PATH`, `B_CA_CERT_CONTAINER_PATH`, `containers/compose.ca.yaml`) | реализовано в W1 (D-111/D-113); PEM вне репозитория | любой live-прогон B (T-12, T-18) |
| P-W2-4 | Alfagen key в `ALFAGEN_API_KEY` (только env B) | действует; ключ не читается и не печатается (D-112/D-122) | T-12, T-18 live-часть |
| P-W2-5 | Docker socket + `DOCKER_GID` для C app, риск принят D-079 | действует (D-109) | T-15 (container GC), T-18 (inspect) |
| P-W2-6 | Стенд PR для live-проверок T-12/T-18 | PR #1 закрыт (D-128) — нужен новый стенд для live-части B; readability-часть T-13 от живого стенда больше не зависит (D-135) | T-12, T-18 (manual) |

## 10. Риски

| ID | Риск | Влияние | Митигация / проверка |
|---|---|---|---|
| R-D-079 | C app имеет доступ к Docker socket (принято для прототипа, D-079) | Компрометация C = компрометация Docker host | B без socket/PAT/DB/host FS; egress только provider; T-18 добавляет inspect-проверки; остаточный риск фиксируется в runbook |
| R-SC-1 | Supply chain OpenCode: pinned 2.4.2 и digest, но обновление вручную (spec §11.6, RD-1) | Регрессия поведения агентов/JSONL после обновления | T-12 закрепляет runtime-аудит `tool_names` и детерминизм; T-18 — fail closed на forbidden tool; обновление только после `debug config`/`debug agents` |
| R-W2-1 | Перевод `caplog`-тестов на JSON-поля при default `LOG_FORMAT=json` | Тесты могут проверять подстроки старого текстового формата и ломаться | Проверять `level`/`event`/`message`/`run_id` как JSON-поля (D-131); `LOG_FORMAT=text` только для dev |
| R-W2-2 | Индексы/миграция на живой БД | Ошибка Alembic блокирует T-17 и dry-run | Отдельная миграция `0002`, прогон на PostgreSQL, обратимость |
| R-W2-3 | Caps/readability не проходят на реальных PR (RD-6) | T-13/T-19 не закрываются | Caps из настроек (D-133), fixture-чек-лист на 5 dry-run репозиториях (D-135), prompt tuning; живая оценка — T-19 |
| R-W2-4 | Live-часть T-12/T-18 без окружения | DoD подтверждается только частично | Ручные проверки §5, явная пометка `manual` в evidence |

## 11. Exit criteria W2

- [ ] T-12…T-18 выполнены и проверены (`verified`), у каждой есть отчёт
      реализации и отчёт проверки в `docs/06-implementation/` и
      `docs/07-verification/`. По состоянию на 2026-12-07: T-15 `verified`
      (D-138), T-14 `verified` (D-148), T-13 `in_progress` (fix round).
- [x] **T-15 закрыт:** статусы `validating`/`repairing`/`publishing`, включая
      `repairing → running`; recovery без дубля review (AC-8); stale B-контейнеры
      убираются sweeper-ом, **container GC подтверждён независимым live-probe**
      (fresh/active/stale, `removed=1` только stale) — F-1/D-138, B-W2-8
      `resolved`; `publication_attempts` наблюдается. Evidence:
      `docs/06-implementation/T-15.md`, `docs/07-verification/T-15.md`.
- [ ] Покрыты критерии приёмки: **AC-7, AC-8, AC-10, AC-11, AC-12, AC-13,
      AC-15, AC-16, AC-17, AC-19, AC-21, AC-22, AC-24, AC-25, AC-26** — каждый
      подтверждён тестом/прогоном/логом, а не только заявлением.
- [ ] Retention/purge работают: DB 30 дней, deliveries 7 дней, debug-артефакты
      24 ч; данные не хранятся дольше (spec §10.6); индексы `finished_at`/
      `received_at` применены миграцией.
- [ ] Наблюдаемость (T-16 закрыт только при наличии обоих пунктов):
      **JSON-логи по spec §12.1** — default `LOG_FORMAT=json`, канонические
      события в поле `event`, текущие текстовые имена в `message`, поля
      `run_id`/`queue_wait_ms`/`app_version`/`spec_version`/`redacted_count`/
      `dropped_findings`/`publication_attempts` присутствуют (D-131/D-134);
      и **метрики по spec §12.2** — `GET /metrics` отдаёт все counters
      (`webhook_total`, `poll_total`, `jobs_total`, `runs_total`,
      `publication_total`, `retries_total`, `repair_total`, `duplicates_total`,
      `redactions_total`, `blocked_total`), histograms (`run_duration_seconds`,
      `queue_wait_seconds`, `opencode_duration_seconds`,
      `publication_duration_seconds`) и gauges (`queue_depth`, `active_runs`,
      `oldest_queued_age_seconds`, `disk_free_bytes`); по `run_id`
      восстанавливается прогон (AC-25); в логах нет body/diff/секретов/PII.
      Новых колонок в `runs` для этих полей нет (D-134).
- [x] Output policy (T-14, D-144/D-145, **verified D-148**):
      **структурные блоки работают** — hard
      secret блокирует review; soft PII (email/телефон/`tel:`) редактируется в
      `[REDACTED]` с `redacted_count`; внешние URL (при `BLOCK_EXTERNAL_URLS`),
      raw JSON, severity table, shell-блок и automation note блокируют;
      `SECRET_SCAN_ENABLED` влияет на поведение. `suspected_injection=true` —
      **только security event в лог**, публикация разрешается (без «усиления
      скана»). Узкий набор императивов D-145 блокирует. **Документированные FN**
      (§3.1, таблица D-144/D-145) перечислены в evidence с причиной. **Spec
      приведён к D-144:** §5.4/§6.6/§8.4/§11.3 обновлены (D-148), D-W2-3
      `resolved`. Evidence: `docs/06-implementation/T-14.md`,
      `docs/07-verification/T-14.md` (1083 теста).
- [ ] T-13 (caps из настроек, severity, язык `auto`, empty/partial): критерий
      **открыт до fix round** — F-1 (`task.json.caps` без clamp → контракт §5.8),
      F-2 (тест-гап publisher-guard), F-3/F-4 NIT. Ожидает: clamped caps в
      `task.json`, тесты publisher с заниженными caps, пересчёт evidence,
      readability fixture-чек-лист (D-135); повторная проверка против §11.
- [ ] Параллельные сабагенты: нет записи в checkout, `git status` чистый,
      агрегация детерминирована, write-attempt → fail closed (AC-26);
      runtime-аудит `tool_names` не содержит запрещённых инструментов (AC-19).
- [ ] Runbook (`reviewer/README.md`) описывает запуск, остановку, конфигурацию,
      purge/retention и поиск evidence; отдельно отмечен риск D-079.
- [ ] Полный набор тестов с PostgreSQL, `ruff`/`format`/`mypy`/
      `uv lock --check` зелёные; новых секретов/PII в репозитории и логах нет.
- [ ] Отклонения D-129…D-148 отражены в этом плане и decision log; D-140
      отменён, D-143 superseded (D-144/D-145), D-W2-3 `resolved` (D-148); новых
      незафиксированных отклонений нет; spec правился только вне этого плана.
- [ ] W3 (T-19) и deferred T-20…T-24 не начаты.

## 12. Как продолжить с чистого листа

Новая сессия должна прочитать:

1. `AGENTS.md`;
2. `docs/00-process/state.yaml`;
3. `docs/00-process/decision-log.md` (в первую очередь D-079, D-111, D-122,
   D-126…D-148);
4. `docs/04-spec/spec.md` (§2.1/§2.2, §4.4, §5.3/§5.4, §6.3…§6.5, §7.3, §9.3,
   §10.5/§10.6, §11, §12, §14, §15, §16.5);
5. `docs/05-decomposition/decomposition.md` §3.3 (T-12…T-18) и §4 (трассировка);
6. этот план;
7. последние отчёты: `docs/06-implementation/T-<N>.md` и
   `docs/07-verification/T-<N>.md` для задач, помеченных `done`/`verified`
   в §3.

**Текущая точка:** **T-13 — fix round** (`NEEDS_WORK`, 2 MINOR + 2 NIT).
T-15 **`verified`** (D-138) и T-14 **`verified`** (D-148); evidence —
`docs/06-implementation/T-15.md`/`docs/07-verification/T-15.md` и
`docs/06-implementation/T-14.md`/`docs/07-verification/T-14.md`.
`state.yaml` и `decision-log.md` ведёт оркестратор.

**Что уже сделано:**

- W1 закрыт: T-1…T-11 `verified`, live-прогоны подтверждены (D-114, D-119,
  D-127), код закоммичен и запушен (`59e69da`, D-128), PR #1 закрыт без merge.
- Утверждённые spec v1 и декомпозиция (D-076, D-077) не менялись.
- Решения W2 зафиксированы: D-129 (порядок), D-130 (язык в C), D-131
  (`LOG_FORMAT=json` по умолчанию, `event`/`message`, `/metrics`), D-132
  (GC/purge в sweeper, индексы), D-133 (caps из настроек), D-134 (поля §12.1
  только в логи/метрики, без новых колонок `runs`), D-135 (readability на
  dry-run fixture-репозиториях), D-136 (стадии через `stage_reporter`),
  D-137 (verifier T-15 раунд 1 `NEEDS_WORK`), D-138 (T-15 `APPROVE`),
  D-140 (отменён), D-143 (superseded частично), D-144/D-145 (финальная output
  policy), D-146/D-147/D-148 (T-14 `verified`: markdown-FN, whitelist клаузы,
  компактные отчёты проверки, spec §5.4/§6.6/§8.4/§11.3 → D-144).
- **T-15 `verified` (D-138):** стадии `validating`/`repairing`/`publishing`
  (включая `repairing → running`), периодический sweeper, container GC и
  `publication_attempts`. F-1 подтверждён независимым live-probe verifier-а
  (fresh/active/stale, `removed=1` только stale), F-2 доказан мутацией, F-3
  `repairing → running`, F-6 — 952→956. **956 passed** с PostgreSQL.

**Что идёт сейчас:** **T-13 fix round** — `implementer` закрывает F-1
(`task.json.caps` из clamped `ReviewCaps.from_settings`), F-2 (тесты
publisher-guard с заниженными `MAX_FINDINGS`/`MAX_INLINE_FINDINGS`) и NIT
F-3/F-4 (пересчёт evidence, PR-текст сценария readability).

**Что делать дальше:**

1. Закрыть T-13 fix round (F-1/F-2/F-3/F-4), полный прогон тестов, затем
   повторная verifier-проверка против §11; при `APPROVE` — T-13 → `verified`.
2. После T-13 verified — **T-16** → T-12 → T-17 → T-18 (порядок D-129).
3. T-16 делать по D-131/D-134: default `LOG_FORMAT=json`, канонические события
   в `event`, текущие текстовые имена в `message`, поля §12.1 только в
   лог/метрики, полный набор метрик §12.2 на `/metrics`. B-W2-4 снят решением
   D-134 — решения за implementer-а здесь больше не нужны.
4. T-13 readability закрывать fixture-чек-листом на 5 dry-run репозиториях
   (D-135); живая ручная оценка — T-19. B-W2-7 снят.
5. Перед T-17 заложить Alembic `0002` (индексы `finished_at`/`received_at`).
6. Перед live-частью T-12/T-18 — поднять окружение (P-W2-1), CA (P-W2-3) и
   определить стенд PR (P-W2-6).

**Что нельзя трогать:**

- `docs/04-spec/spec.md` и `docs/05-decomposition/decomposition.md` — только
  через deviation + decision log;
- `docs/00-process/state.yaml` и `docs/00-process/decision-log.md` — пишет
  оркестратор;
- `.opencode/` (dev harness) и артефакты фаз вне `reviewer/`;
- `docs/06-implementation/plans/w1-vertical-slice.md` (закрытый план W1);
- deferred T-20…T-24 и W3/T-19;
- `.env` и secret store — не читать, не печатать, не грепать, не
  `source`-ить, не интерполировать (D-112, D-122); `docker compose config`
  запрещён.

**Где evidence:** `docs/06-implementation/T-12.md`…`T-18.md` и
`docs/07-verification/T-12.md`…`T-18.md` (по мере выполнения, §7);
историческое evidence W1 — `docs/06-implementation/T-1.md`…`T-11.md`,
`docs/06-implementation/T-10-control-run.md`, `docs/07-verification/T-1.md`…
`T-11.md`; сводки — §7 этого плана и §7 плана W1.

## 13. Критерии завершения волны/эпика

**Статус волны: `in_progress` (открыт 2026-12-06).**

- [ ] Все задачи §3 в статусе `done` или `verified`; для каждой есть отчёт
      реализации и отчёт проверки; нет `in_progress`/`blocked` без явной
      причины (по состоянию на 2026-12-07: T-15 `verified` (D-138), T-14
      `verified` (D-148), T-13 `in_progress` (fix round), остальные `todo`).
- [ ] Exit criteria §11 W2 выполнены полностью; каждый AC из списка §11 имеет
      evidence-ссылку, а не только отметку.
- [ ] Отклонения и уточнения отражены: D-129…D-148 в §6 и decision log;
      D-140 отменён, D-143 superseded (D-144/D-145), D-W2-3 `resolved` (D-148);
      D-W2-1/D-W2-2 закрыты решениями D-134/D-135, а не забыты.
- [ ] Блокеры B-W2-1…B-W2-9 закрыты или явно переведены в `deferred`/
      tech debt с причиной и владельцем (B-W2-8 закрыт — live-probe GC, D-138;
      B-W2-9 — принятый остаточный риск prompt injection, D-144/D-148).
- [ ] План обновлялся после каждой задачи: статусы, текущий фокус, evidence,
      changelog; план позволяет продолжить работу без истории чата.
- [ ] Ограничения W2 соблюдены: spec не переписан, W3 (T-19) и deferred
      T-20…T-24 не начаты, кода вне `reviewer/` нет.
- [ ] Технический долг зафиксирован: ротация `GITHUB_PAT` — B-9 (D-126);
      стенд PR для live-части T-12/T-18 — P-W2-6. Readability T-13 от живого
      стенда не зависит (D-135).
