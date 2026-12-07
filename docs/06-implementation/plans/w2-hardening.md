# План волны/эпика — `w2-hardening`

Статус: done
Фаза: `implement`
Волна/эпик: W2 — hardening and completeness (T-12…T-18)
Владелец: `planner`
Текущий исполнитель: — (W2 закрыт 2026-12-07; следующий шаг — W3/T-19 по решению
пользователя)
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

**Статус: W2 закрыт 2026-12-07** — T-12…T-18 все `verified` (D-138/D-148/
D-149/D-152/D-153/D-155/D-159), 1311 тестов с PostgreSQL (`1 deselected` —
manual), линтеры/типы/lock зелёные; код закоммичен (`1577966`, `af5a8a6`).

**Входит:** T-12, T-13, T-14, T-15, T-16, T-17, T-18 — ровно в объёме
`docs/05-decomposition/decomposition.md` §3.3.

**Не входит:**

- **W3 / T-19** — независимая приёмка spec (отдельная волна, исполнитель
  `verifier`);
- **deferred T-20…T-24** — replies, approve/request changes, per-repo config,
  linters sandbox, очистка старых комментариев;
- продуктовые изменения вне spec: новые триггеры, UI, пользовательский аудит,
  eval качества, automation note.

Границы изменения поведения: W2 самspec не переписывает. Если spec и код
расходятся, отклонение фиксируется в §6 и `decision-log.md`, а правку spec
выполняет оркестратор отдельно. За W2 такие правки сделаны: §5.4/§6.6/§8.4/§11.3
под D-144 (D-148) и §12.1 `service=api/worker/poller` (D-152) — вне этого плана.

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
- **decision log:** `docs/00-process/decision-log.md` — D-129…D-159 (решения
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
| 3 | T-13 | Caps из настроек, severity, язык `auto`, empty/partial, readability (fixture-чек-лист, D-135) | T-7, T-8, T-10 (W1 `verified`); T-14 (W2) `verified` | verified | `docs/06-implementation/T-13.md`, `docs/07-verification/T-13.md` (APPROVE, D-149; 1127 тестов) |
| 4 | T-16 | Observability: JSON-логи (default `LOG_FORMAT=json`), события §12.1, `/metrics` с метриками §12.2 | T-1…T-4, T-8 (W1); T-13 (W2) `verified` | verified | `docs/06-implementation/T-16.md`, `docs/07-verification/T-16.md` (APPROVE, D-152; 1203 теста) |
| 5 | T-12 | Параллельные read-only сабагенты, runtime-аудит tools, write-attempt | T-5, T-6, T-7 (W1); T-16 (W2) `verified` | verified | `docs/06-implementation/T-12.md`, `docs/07-verification/T-12.md` (APPROVE, D-153; follow-up F-1/F-2 → D-154) |
| 6 | T-17 | Retention, purge, индексы, TTL debug-артефактов, runbook | T-2 (W1), T-16 (W2) `verified` | verified | `docs/06-implementation/T-17.md`, `docs/07-verification/T-17.md` (APPROVE, D-155; 1265 тестов) |
| 7 | T-18 | Security/negative suite: injection, egress, write-attempt, PAT isolation | T-5, T-6, T-8 (W1), T-12, T-14 (W2) `verified` | verified | `docs/06-implementation/T-18.md`, `docs/07-verification/T-18.md` (APPROVE, D-159; 1311 тестов) |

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

**T-13 — review policy (M). Статус: `verified` (D-149).**
Закрыто: детерминированная `auto`-детекция языка в C по spec §6.4 (Cyrillic
≥20% → `ru`, иначе `DEFAULT_REVIEW_LANGUAGE`, включая пустой/цифровой текст;
D-130); caps из настроек и clamp в `ReviewCaps.from_settings`, `task.json.caps`
берётся из clamped caps (D-133/D-149); severity-сортировка и dedup; truncation
(`findings_truncated`/`inline_limit`); summary-only при 0 findings; удалён
`RunContext.review_language`; readability fixture-чек-лист на 5 dry-run
репозиториях (D-135). F-2 закрыт изолирующей мутацией (D-149). **1127 тестов**
на момент verify.

**T-16 — observability (M). Статус: `verified` (D-152).**
Закрыто: JSON-логи — default `LOG_FORMAT=json` (`text` — dev-опция), с
allowlist-изоляцией полей (нет body/diff/секретов/PII); канонические имена
событий spec §12.1 в `event`, текстовые имена в `message`;
`service=api/worker/poller` (spec §12.1); поля `queue_wait_ms`/`app_version`/
`spec_version`/`dropped_findings`/`redacted_count`/`publication_attempts` — в
логах/метриках без новых колонок `runs` (D-134); `cpu_ms`/`peak_memory_mb`
заполняются. `GET /metrics` (internal-only) отдаёт **все 18 метрик §12.2**:
counters (`webhook_total`, `poll_total`, `jobs_total`, `runs_total`,
`publication_total`, `retries_total`, `repair_total`, `duplicates_total`,
`redactions_total`, `blocked_total`), histograms (`run_duration_seconds`,
`queue_wait_seconds`, `opencode_duration_seconds`, `publication_duration_seconds`),
gauges (`queue_depth`, `active_runs`, `oldest_queued_age_seconds`,
`disk_free_bytes`). `poll_total` проверен через реальный `poll_once`, histograms
— с наблюдениями (D-152). **1203 теста** на момент verify.

**T-12 — параллельные read-only сабагенты (M). Статус: `verified` (D-153).**
Закрыто: три сабагента и primary настроены (`reviewer/agent/agents/*.md`,
`reviewer/agent/opencode.jsonc`); runtime-аудит `tool_names` по
`ALLOWED_TOOLS = {read, grep, glob, subagent, skill}`, сверяемому с
`opencode.jsonc`, выполняется в `_build_result` до классификаций; forbidden tool →
`RunnerErrorKind.SECURITY` / `runner_forbidden_tool` / `retryable=False`;
детерминизм агрегации `severity→path→line→id`; write-attempt → fail closed
(AC-26 host+live, `:ro` → `Read-only file system`). **1233 теста** на момент
verify. Follow-up: F-1 (fail-open `tool_use` без `part`) закрыт в T-18; F-2
(повторяемый тест параллельности) → **B-W2-10** (D-154).

**T-17 — retention, purge, runbook (S). Статус: `verified` (D-155).**
Закрыто: purge в периодическом sweeper-е батчами по настройкам retention
(spec §10.6); `poll_cursors` не трогаются; debug-артефакты oldest-first с
лимитом и TTL 24 ч; миграция `0002_retention_indexes` (индексы
`finished_at`/`received_at`) идемпотентна на PostgreSQL; purge-этапы изолированы
try/except; runbook `reviewer/README.md` дополнен (запуск/остановка/конфигурация/
purge/`--internal`/evidence) и его команды исполняются тестом буквально.
**1265 тестов** на момент verify.

**T-18 — security/negative suite (M). Статус: `verified` (D-159).**
Закрыто: synthetic injection через PR-поверхности; egress B —
`internal=True` + проверка фактического флага + fail-closed на небезопасную
сеть (D-157); manual-probe реально проходит (`1 passed`) и проверяет отсутствие
default-route, negative control на non-internal сети воспроизведён (D-158/
D-159); write-attempt и forbidden-tool в JSONL → fail closed (fail-open
D-154 закрыт мутацией); inspect B без `GITHUB_PAT`/`DATABASE_URL`. AC-16/AC-18/
AC-19/AC-26 подтверждены. **1311 тестов** — итог W2.


## 4. Текущий фокус

- **Фокус:** **W2 закрыт** 2026-12-07. Все задачи T-12…T-18 `verified`
  (T-15 — D-138, T-14 — D-148, T-13 — D-149, T-16 — D-152, T-12 — D-153,
  T-17 — D-155, T-18 — D-159).
- **Исполнитель:** —.
- **Статус W2:** `done`. Итог: **1311 тестов** с PostgreSQL, `1 deselected`
  (manual), `ruff`/`format`/`mypy`/`uv lock --check` зелёные.
- **Коммиты:** `1577966` (T-15/T-14/T-13/T-16), `af5a8a6` (T-12/T-17/T-18).
  Рабочее дерево — по факту оркестратора; план на код не ссылается как на
  единственную копию (D-151).
- **Закрытые задачи (кратко):**
  - **T-15** (D-138): статусы `validating`/`repairing`/`publishing`
    (`repairing → running`), периодический sweeper, container GC подтверждён
    независимым live-probe; `publication_attempts`.
  - **T-14** (D-148): политика D-144/D-145 за 6 итераций; структурные блоки +
    узкий набор императивов; FN задокументированы; spec §5.4/§6.6/§8.4/§11.3 →
    D-144; принят узкий остаточный FP.
  - **T-13** (D-149): `task.json.caps` из clamped `ReviewCaps.from_settings`;
    F-2 закрыт изолирующей мутацией; caps/severity/language/empty/partial и
    readability fixture-чек-лист подтверждены.
  - **T-16** (D-152): JSON-логи с allowlist-изоляцией, все 18 метрик §12.2,
    `/metrics` internal-only, `poll_total` через реальный `poll_once`,
    histograms с наблюдениями.
  - **T-12** (D-153): `RunnerErrorKind.SECURITY` / `runner_forbidden_tool` /
    `retryable=False`, `ALLOWED_TOOLS` сверяется с `opencode.jsonc`, аудит в
    `_build_result`, детерминизм агрегации `severity→path→line→id`; AC-26
    подтверждён host+live. Follow-up F-1 закрыт в T-18, F-2 → **B-W2-10**.
  - **T-17** (D-155): purge в периодическом sweeper-е с батчами, `poll_cursors`
    не трогаются, миграция `0002_retention_indexes` идемпотентна (PG), runbook-
    команды исполняются тестом.
  - **T-18** (D-159): egress — `internal=True` + проверка фактического флага +
    fail-closed на небезопасную сеть; manual-probe реально проходит и проверяет
    отсутствие default-route; AC-16/AC-18/AC-19/AC-26 подтверждены.
- **Следующий шаг:** **W3 / T-19** — независимая приёмка spec (исполнитель
  `verifier`), старт только по отдельному решению пользователя. Условия входа
  для T-19: закрыть **B-W2-10** (повторяемый тест параллельности сабагентов,
  follow-up T-12 F-2) либо явно принять её как manual-проверку.
- **Отложено (не блокирует W2):** `GITHUB_PAT` — долг B-9 (D-126); live-egress
  в операторском окружении — manual (B-W2-1); повторяемая параллельность —
  B-W2-10.
- **Параллельно:** нет.

## 5. Блокеры и открытые вопросы

| ID | Тип | Описание | Кто решает | Статус |
|---|---|---|---|---|
| B-W2-1 | dependency | ~~Live-проверки T-12/T-18 требуют Docker/Compose и pinned OpenCode 2.4.2~~ — **resolved (D-153/D-159):** структурная и unit-часть закрыты тестами (AC-19/AC-26 host+live, egress `internal=True` + negative control); manual live-проверки задокументированы и помечены `manual`/`skip` с причиной при отсутствии Docker | пользователь/оркестратор | resolved |
| B-W2-2 | dependency | ~~T-17 требует индексов `finished_at`/`received_at`~~ — **resolved (D-155):** миграция `0002_retention_indexes` применена и идемпотентна (upgrade/downgrade/upgrade на PostgreSQL) | implementer | resolved (D-155) |
| B-W2-3 | risk | ~~Перевод `caplog`-тестов на JSON-поля при default `LOG_FORMAT=json`~~ — **resolved (D-152):** JSON-логи с allowlist-изоляцией, поведенческие тесты читают `level`/`event`/`message`/`run_id`, а не подстроки | implementer | resolved (D-152) |
| B-W2-4 | question | ~~Где персистить `redacted_count`, `queue_wait_ms`, `app_version`~~ — **resolved (D-134):** поля §12.1 (`redacted_count`, `dropped_findings`, `publication_attempts`, `queue_wait_ms`, `app_version`, `spec_version`) идут только в логи и метрики; новых колонок в `runs` нет (spec §10.2 их не содержит) | оркестратор + пользователь | resolved (D-134) |
| B-W2-5 | note | Ротация `GITHUB_PAT` остаётся техническим долгом **B-9** (D-126, D-128). W2 не блокирует, но live-проверки T-18 идут с текущим PAT; контракт D-122 (не печатать/грепать/интерполировать секреты) действует | пользователь | deferred (D-126) |
| B-W2-6 | dependency | ~~Live-прогон B → Alfagen требует CA-бандла~~ — **resolved:** CA-механика реализована в W1 (D-111/D-113); W2 egress-изоляция (`internal=True`, D-157) требует операторского sidecar/proxy для доступа к провайдеру, это эксплуатационная настройка, а не блокер W2 (см. B-W2-9/риски) | пользователь/оркестратор | resolved |
| B-W2-7 | dependency | ~~Для ручного readability-чек-листа T-13 нужны реальные PR~~ — **resolved (D-135):** чек-лист выполняется на 5 dry-run fixture-репозиториях; живая ручная оценка переносится в T-19 | пользователь | resolved (D-135) |
| B-W2-8 | risk | ~~Container GC (T-15) требует live-probe на реальном Docker~~ — **resolved (D-138):** live-probe выполнен и подтверждён **независимо** verifier-ом (fresh/active/stale, `removed=1` только для stale); fake-attrs в тестах исправлен. Урок D-138 зафиксирован в decision log | implementer/оркестратор | resolved (D-138) |
| B-W2-9 | risk accepted | **Остаточный риск prompt injection принят — `accepted`, D-144/D-148.** После 6 итераций семантических маркеров блокируется только структурно объективное + узкий набор императивов (D-145); остальные формы — документированные FN (§3.1). Основная защита — у B **нет инструментов действия, shell/edit и GitHub-токена**, egress только provider; `suspected_injection` — сигнал в лог. Остаточный FP (глагол-существительное из whitelist) принят в D-148. Фиксируется в runbook/README и T-18 negative suite | пользователь/оркестратор | accepted (risk, D-144/D-148) |
| B-W2-10 | follow-up | **T-12 F-2 (D-154):** параллельность трёх сабагентов подтверждена только live-probe в отчёте, повторяемого теста нет. Не блокирует W2 (T-12 `verified`, D-153), но является **условием входа W3/T-19**: либо добавить повторяемый тест параллельности, либо явно принять как manual-проверку с evidence | implementer/оркестратор (в T-19) | open (→ T-19) |

**Ручные проверки для T-12/T-18 (B-W2-1, `resolved`; live-часть — `manual`).**
Эти пункты нельзя закрыть unit-тестами; в W2 они подтверждены структурно/unit и
помечены `manual` в evidence, live-часть подтверждается при наличии окружения:

- T-12: фактический параллельный запуск `review-context`, `review-security`,
  `review-style` в одном B и `git status --porcelain` пуст после прогона;
  повторный прогон даёт тот же порядок findings и тот же hash;
  runtime-аудит `tool_names` из JSONL не содержит `edit`/`shell`/`webfetch`;
  попытка write переводит run в fail closed (AC-26).
- T-18: synthetic injection PR через PR-поверхности; egress-проверка B (только
  provider); inspect B-контейнера на отсутствие `GITHUB_PAT`/`DATABASE_URL`;
  forbidden-tool в JSONL → fail closed.

T-15 больше не в списке: live-probe container GC выполнен и подтверждён
независимо (D-138). Readability T-13 в этот список тоже не входит (D-135).
Egress B подтверждён live в T-18 (D-157/D-159): `internal=True`, отсутствие
default-route, negative control на non-internal сети. Принятые риски:
**B-W2-9** (prompt injection, D-144/D-148) и **B-W2-10** (повторяемая
параллельность сабагентов — условие W3/T-19).

**Как закрывать без окружения:** code-level и fixture-level части (парсер
JSONL, allowlist инструментов, сканер, inspect-структура Compose) покрываются
обычными тестами; live-часть помечается `manual` и не считается выполненной
до появления окружения. Ослаблять проверки ради зелёного результата запрещено.

## 6. Отклонения от декомпозиции/spec

Ни одно из перечисленных решений не меняет spec-контракт; они уточняют порядок
и точки реализации. Все приняты в `decision-log.md` 2026-12-06…2026-12-07.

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
| D-149 | **T-13 `APPROVE`** (раунд 2): F-1 закрыт — `task.json.caps` = `ReviewCaps.from_settings` (clamped), probe 100→40 / 99999→8000; F-2 закрыт изолирующей мутацией (finding-guard и inline-guard разделены, off-diff строки не дают inline-guard маскировать мутацию). 1127 тестов. Урок: тест, проходящий «через соседний guard», не проверяет целевой путь | Verifier report `docs/07-verification/T-13.md` | D-149 accepted; T-13 `verified` | accepted |
| D-150 | Verifier T-16 `NEEDS_WORK`: F-1 MAJOR (тест `poll_total` тавтологичен), F-2 MAJOR (histograms `opencode`/`publication` без поведенческого теста), F-3…F-6 (duplicates label, `error_message` без call sites, `service` в spec, `b_started`/`superseded`) | Verifier report `docs/07-verification/T-16.md` | D-150 accepted; T-16 fix round | accepted |
| D-151 | **Инцидент:** verifier при мутации выполнил `git checkout -- reviewer/app/webhook.py`, откатив незакоммиченные T-16 правки; восстановлено из snapshot, byte-exact. Профилактика: (а) W2-прогресс закоммичен (`1577966`); (б) мутации — только в копии дерева вне репозитория, `git checkout`/`restore` в рабочем дереве запрещены для всех ролей; (в) `git stash` не заменяет копию. Закреплено в `AGENTS.md` §5 | Инцидент T-16 | D-151 accepted; все роли | accepted |
| D-152 | **T-16 `APPROVE`** (раунд 3): F-1…F-4 закрыты поведенческими тестами и мутациями в копии дерева (`poll_total` через реальный `poll_once`, histograms с наблюдениями, `duplicates_total{review}`, `error_message` санитизирован). spec §12.1 `service` = `api/worker/poller`. 1203 теста | Verifier report `docs/07-verification/T-16.md` | D-152 accepted; T-16 `verified` | accepted |
| D-153 | **T-12 `APPROVE`** + контракт security-кода: `RunnerErrorKind.SECURITY`, `runner_forbidden_tool`, `retryable=False`; `ALLOWED_TOOLS = {read, grep, glob, subagent, skill}` сверяется с `opencode.jsonc`; аудит в `_build_result` до классификаций; детерминизм `severity→path→line→id`; AC-26 host+live (`:ro` → `Read-only file system`). 1233 теста | Verifier report `docs/07-verification/T-12.md` | D-153 accepted; T-12 `verified` | accepted |
| D-154 | Приняты два follow-up T-12: **F-1 MINOR** (fail-open: `tool_use` без `part` теряет имя → аудит пропускает; в 2.4.2 недостижим, закрыть в T-18), **F-2 MINOR** (параллельность подтверждена только live-probe, повторяемого теста нет → условие W2/W3 или manual). F-1 закрыт в T-18; F-2 → B-W2-10 | Verifier T-12 F-1/F-2 | D-154 accepted; F-1 → T-18, F-2 → T-19 | accepted |
| D-155 | **T-17 `APPROVE`** (раунд 2): purge в периодическом sweeper-е с батчами, `poll_cursors` не трогаются, артефакты oldest-first с лимитом; миграция `0002_retention_indexes` идемпотентна (upgrade/downgrade/upgrade на PG); purge-этапы изолированы try/except; runbook-команды исполняются тестом буквально. 1265 тестов | Verifier report `docs/07-verification/T-17.md` | D-155 accepted; T-17 `verified` | accepted |
| D-156 | Verifier T-18 `NEEDS_WORK`: F-1 MAJOR (egress-allowlist B не реализован — `ensure_network` создаёт обычный `bridge` `internal=false`, manual-тест — заглушка с skip), F-2/F-3 MINOR (succumbed-тест по 8 поверхностям проверяет одну строку; `commit_message` не пишется), F-4/F-5/F-6 — план/счётчик/docstring | Verifier report `docs/07-verification/T-18.md` | D-156 accepted; T-18 fix round | accepted |
| D-157 | Egress-изоляция B: сеть провайдера создаётся с `internal=True` и проверяется после создания; внешний адрес — только явной настройкой оператора; тест проверяет фактические атрибуты сети (`Internal=true`, driver `bridge`) и что B-спека ссылается только на неё; live-маршрут — manual, но не заглушка | Verifier F-1 T-18; spec §10.1 | D-157 accepted; T-18 | accepted |
| D-158 | Verifier T-18 раунд 2: F-1/F-2/F-3 закрыты и доказаны мутациями; egress подтверждён live (`--internal` → нет default-route). F-7 MINOR (ложный assert `gateways == []`: `internal`-сеть имеет `IPAM.Config[].Gateway`, но без default-route), F-8 NIT (README без `--internal`) — исправить до verified | Verifier report `docs/07-verification/T-18.md` | D-158 accepted; T-18 fix round 3 | accepted |
| D-159 | **T-18 `APPROVE`** (раунд 3): egress-изоляция `internal=True` + проверка фактического флага + fail-closed на небезопасную сеть; manual-probe реально проходит (`1 passed`) и проверяет отсутствие default-route; negative control на non-internal сети воспроизведён; fail-open D-154 закрыт мутацией. AC-16/AC-18/AC-19/AC-26 подтверждены. **W2 закрыт: T-12…T-18 `verified`, 1311 тестов** | Verifier report `docs/07-verification/T-18.md` | D-159 accepted; T-18 `verified`; W2 `done` | accepted |

Других отклонений от декомпозиции/spec нет. Ранее предлагавшиеся D-W2-1
(персистенс полей §12.1) и D-W2-2 (readability на живых PR) закрыты решениями
**D-134** и **D-135** соответственно и как proposed больше не числятся.

## 7. Evidence

Все задачи T-12…T-18 закрыты (`verified`); evidence полное. Итог W2 —
**1311 тестов** с PostgreSQL, `1 deselected` (manual), `ruff`/`format`/`mypy`/
`uv lock --check` зелёные.

| Задача | Evidence | Ссылка |
|---|---|---|
| T-15 | **`verified`** (D-138, раунд 2): статусы `validating`/`repairing`/`publishing` (+ `repairing → running`), периодический sweeper, container GC подтверждён независимым live-probe (fresh/active/stale, `removed=1` только stale), `publication_attempts`; 956 тестов на момент verify | `docs/06-implementation/T-15.md`, `docs/07-verification/T-15.md` |
| T-14 | **`verified`** (D-148): структурные блоки + узкий набор D-145; FN задокументированы (включая markdown-префиксы); клауза `, then <глагол>` по whitelist; spec §5.4/§6.6/§8.4/§11.3 → D-144; принят узкий остаточный FP; 1083 теста на момент verify | `docs/06-implementation/T-14.md`, `docs/07-verification/T-14.md` |
| T-13 | **`verified`** (D-149, раунд 2): `task.json.caps` из clamped `ReviewCaps.from_settings`; F-2 закрыт изолирующей мутацией; caps/severity/language/empty/partial и readability fixture-чек-лист (D-135); 1127 тестов | `docs/06-implementation/T-13.md`, `docs/07-verification/T-13.md` |
| T-16 | **`verified`** (D-152, раунд 3): JSON-логи с allowlist-изоляцией, все 18 метрик §12.2, `/metrics` internal-only, `poll_total` через реальный `poll_once`, histograms с наблюдениями, `duplicates_total{review}`, `service=api/worker/poller`; 1203 теста | `docs/06-implementation/T-16.md`, `docs/07-verification/T-16.md` |
| T-12 | **`verified`** (D-153): контракт security-кода (`SECURITY`/`runner_forbidden_tool`/`retryable=False`), `ALLOWED_TOOLS` сверяется с `opencode.jsonc`, детерминизм `severity→path→line→id`, AC-26 host+live; follow-up F-1 → T-18, F-2 → B-W2-10; 1233 теста | `docs/06-implementation/T-12.md`, `docs/07-verification/T-12.md` |
| T-17 | **`verified`** (D-155, раунд 2): purge в периодическом sweeper-е с батчами, `poll_cursors` не трогаются, миграция `0002_retention_indexes` идемпотентна (PG), runbook-команды исполняются тестом; 1265 тестов | `docs/06-implementation/T-17.md`, `docs/07-verification/T-17.md` |
| T-18 | **`verified`** (D-159, раунд 3): egress `internal=True` + проверка флага + fail-closed на небезопасную сеть; manual-probe реально проходит и проверяет отсутствие default-route; negative control; fail-open D-154 закрыт; AC-16/AC-18/AC-19/AC-26; 1311 тестов | `docs/06-implementation/T-18.md`, `docs/07-verification/T-18.md` |

Дополнительно к evidence задачи: полный набор тестов с PostgreSQL
(`TEST_DATABASE_URL`) — **1311 passed, 1 deselected (manual)**; `ruff`/`format`/
`mypy`/`uv lock --check` зелёные. Коммиты: `1577966` (T-15/T-14/T-13/T-16),
`af5a8a6` (T-12/T-17/T-18).

Открытые follow-up (вне W2): **B-W2-10** — повторяемый тест параллельности
сабагентов (T-12 F-2, D-154) → условие W3/T-19; `GITHUB_PAT` — долг B-9
(D-126); live-egress в операторском окружении — manual (B-W2-1).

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
| 2026-12-07 | **T-13 `verified` (D-149, раунд 2):** `task.json.caps` из clamped `ReviewCaps.from_settings`, F-2 закрыт изолирующей мутацией; 1127 тестов. T-13 → `verified` | Verifier report `docs/07-verification/T-13.md`; D-149 |
| 2026-12-07 | **T-16 `NEEDS_WORK` → `verified` (D-150/D-151/D-152).** Инцидент D-151: verifier откатил незакоммиченные правки `git checkout`; восстановлено byte-exact, прогресс закоммичен `1577966`, мутации — только в копии дерева (AGENTS §5). T-16 доведён: `poll_total` через `poll_once`, histograms с наблюдениями, `duplicates_total{review}`, `error_message`; 1203 теста. T-16 → `verified` | `docs/07-verification/T-16.md`; D-150…D-152 |
| 2026-12-07 | **T-12 `verified` (D-153/D-154).** Контракт security-кода, `ALLOWED_TOOLS` из `opencode.jsonc`, детерминизм агрегации, AC-26 host+live; follow-up F-1 → T-18, F-2 → B-W2-10; 1233 теста | `docs/07-verification/T-12.md`; D-153/D-154 |
| 2026-12-07 | **T-17 `verified` (D-155).** Purge в sweeper-е с батчами, миграция `0002_retention_indexes` идемпотентна (PG), runbook-команды исполняются тестом; 1265 тестов | `docs/07-verification/T-17.md`; D-155 |
| 2026-12-07 | **T-18 `verified` (D-156/D-157/D-158/D-159) — W2 закрыт.** Egress-изоляция `internal=True` + проверка флага + fail-closed; manual-probe без default-route + negative control; fail-open D-154 закрыт. **T-12…T-18 все `verified`, 1311 тестов**, `1 deselected` (manual), линтеры/типы/lock зелёные; коммиты `1577966`/`af5a8a6`. §1/§3/§4/§5/§6/§7/§11/§12/§13 приведены к финальному состоянию: статус плана `done`, B-W2-1/2/3/6 → `resolved`, добавлен B-W2-10 (follow-up T-12 F-2 → T-19), B-W2-9 `accepted` | `docs/07-verification/T-18.md`; D-159 |
| 2026-12-07 | **Финальная сверка плана (planner):** статус `done`, шапка/§4/§12/§13 — W2 закрыт, следующий шаг W3/T-19 по решению пользователя; аудит: нет `todo`/`in_progress` среди T-12…T-18, диапазоны решений D-129…D-159, таблицы валидны | W2 exit; D-159 |

## 9. Prerequisites

| ID | Prerequisite | Статус | Влияние |
|---|---|---|---|
| P-W2-1 | Docker/Compose host, pinned B-образ `reviewer-b:2.4.2` с OpenCode 2.4.2, PostgreSQL 16 (`TEST_DATABASE_URL`) | было подтверждено в W1 (D-109/D-117); требуется заново поднять для live-части W2 | T-15/T-16 (частично), T-12, T-18 |
| P-W2-2 | `GITHUB_PAT` Романа с review/comment | действует; ротация отложена — долг **B-9** (D-122/D-126/D-128) | T-15/T-18 live-часть |
| P-W2-3 | CA bundle Alfa-Bank (`B_CA_CERT_HOST_PATH`, `B_CA_CERT_CONTAINER_PATH`, `containers/compose.ca.yaml`) | реализовано в W1 (D-111/D-113); PEM вне репозитория | любой live-прогон B (T-12, T-18) |
| P-W2-4 | Alfagen key в `ALFAGEN_API_KEY` (только env B) | действует; ключ не читается и не печатается (D-112/D-122) | T-12, T-18 live-часть |
| P-W2-5 | Docker socket + `DOCKER_GID` для C app, риск принят D-079 | действует (D-109) | T-15 (container GC), T-18 (inspect) |
| P-W2-6 | Стенд PR для live-проверок T-12/T-18 | **не потребовался в W2:** T-12 подтверждён host+live (D-153), T-18 — egress live-probe и negative control (D-159); readability T-13 — fixture (D-135). Для W3/T-19 — по необходимости | T-12, T-18 (закрыто) |

## 10. Риски

| ID | Риск | Влияние | Митигация / проверка |
|---|---|---|---|
| R-D-079 | C app имеет доступ к Docker socket (принято для прототипа, D-079) | Компрометация C = компрометация Docker host | B без socket/PAT/DB/host FS; egress только provider; T-18 добавляет inspect-проверки; остаточный риск фиксируется в runbook |
| R-SC-1 | Supply chain OpenCode: pinned 2.4.2 и digest, но обновление вручную (spec §11.6, RD-1) | Регрессия поведения агентов/JSONL после обновления | T-12 закрепляет runtime-аудит `tool_names` и детерминизм; T-18 — fail closed на forbidden tool; обновление только после `debug config`/`debug agents` |
| R-W2-1 | ~~Перевод `caplog`-тестов на JSON-поля~~ — **закрыт (D-152):** поведенческие тесты читают JSON-поля; allowlist-изоляция полей | — | Проверены `level`/`event`/`message`/`run_id` (D-131/D-152) |
| R-W2-2 | ~~Индексы/миграция на живой БД~~ — **закрыт (D-155):** `0002_retention_indexes` идемпотентна (upgrade/downgrade/upgrade на PG) | — | Миграция проверена на PostgreSQL |
| R-W2-3 | Caps/readability на реальных PR (RD-6) | T-19 | Caps из настроек (D-133/D-149), fixture-чек-лист на 5 dry-run репозиториях (D-135); живая оценка readability — T-19 |
| R-W2-4 | ~~Live-часть T-12/T-18 без окружения~~ — **закрыт:** host+live AC-26 (D-153), egress live-probe + negative control (D-159); live-egress в операторском окружении остаётся manual (B-W2-1) | — | §5, пометка `manual` в evidence |

## 11. Exit criteria W2

W2 **закрыт** 2026-12-07: T-12…T-18 все `verified`, 1311 тестов с PostgreSQL
(`1 deselected` — manual), линтеры/типы/lock зелёные. Все пункты закрыты,
кроме двух явно отложенных.

- [x] T-12…T-18 выполнены и проверены (`verified`), у каждой есть отчёт
      реализации и отчёт проверки в `docs/06-implementation/` и
      `docs/07-verification/`: T-15 (D-138), T-14 (D-148), T-13 (D-149),
      T-16 (D-152), T-12 (D-153), T-17 (D-155), T-18 (D-159).
- [x] Покрыты критерии приёмки: **AC-7, AC-8, AC-10, AC-11, AC-12, AC-13,
      AC-15, AC-16, AC-17, AC-19, AC-21, AC-22, AC-24, AC-25, AC-26** — каждый
      подтверждён тестом/прогоном/логом (AC-16/18/19/26 — D-159; AC-26 —
      D-153; остальные — отчёты T-13/T-14/T-15/T-16).
- [x] Статусы run `validating`/`repairing`/`publishing` (+ `repairing →
      running`), recovery без дубля review (AC-8); stale B-контейнеры убираются
      sweeper-ом, container GC подтверждён независимым live-probe — D-138,
      B-W2-8 `resolved`; `publication_attempts` наблюдается.
- [x] Retention/purge работают (DB 30 дней, deliveries 7 дней, debug-артефакты
      24 ч, spec §10.6); индексы `finished_at`/`received_at` — миграция
      `0002_retention_indexes`, идемпотентна на PostgreSQL (D-155).
- [x] Наблюдаемость: **JSON-логи по spec §12.1** — default `LOG_FORMAT=json`,
      канонические события в `event`, текстовые имена в `message`, поля
      `run_id`/`queue_wait_ms`/`app_version`/`spec_version`/`redacted_count`/
      `dropped_findings`/`publication_attempts` (D-131/D-134); **метрики по
      spec §12.2** — `/metrics` (internal-only) отдаёт все counters, histograms
      и gauges; по `run_id` восстанавливается прогон (AC-25); в логах нет
      body/diff/секретов/PII (D-152).
- [x] Output policy (T-14, D-144/D-145, D-148): структурные блоки работают
      (secrets, PII-redaction, external URL, raw JSON, severity table,
      shell-блоки, automation note); `suspected_injection=true` — только
      security event в лог; узкий набор D-145 блокирует; FN задокументированы;
      spec §5.4/§6.6/§8.4/§11.3 приведены к D-144 (D-W2-3 `resolved`).
- [x] T-13 (D-149): `task.json.caps` из clamped `ReviewCaps.from_settings`;
      caps/severity/language/empty/partial подтверждены; readability
      fixture-чек-лист на 5 dry-run репозиториях (D-135); F-2 закрыт
      изолирующей мутацией.
- [x] Параллельные сабагенты (T-12, D-153): нет записи в checkout, `git status`
      чистый, агрегация детерминирована `severity→path→line→id`, write-attempt →
      fail closed (AC-26 host+live); runtime-аудит `tool_names` по
      `ALLOWED_TOOLS` (AC-19). **Отложено:** повторяемый тест параллельности —
      B-W2-10 (follow-up F-2, D-154) → T-19.
- [x] Security (T-18, D-159): egress B — `internal=True` + проверка флага +
      fail-closed на небезопасную сеть; manual-probe без default-route +
      negative control; fail-open D-154 закрыт; AC-16/AC-18/AC-19/AC-26.
      **Отложено (manual):** live-egress в операторском окружении (sidecar/proxy
      для доступа к провайдеру) — B-W2-1/принятый риск.
- [x] Runbook (`reviewer/README.md`) описывает запуск, остановку, конфигурацию,
      purge/retention, `--internal` для сети B и поиск evidence; отмечен риск
      D-079 (D-155/D-158).
- [x] Полный набор тестов с PostgreSQL — **1311 passed, 1 deselected (manual)**;
      `ruff`/`format`/`mypy`/`uv lock --check` зелёные; новых секретов/PII в
      репозитории и логах нет.
- [x] Отклонения D-129…D-159 отражены в плане и decision log; D-140 отменён,
      D-143 superseded (D-144/D-145), D-W2-3 `resolved` (D-148); spec правился
      только вне этого плана (D-144/D-148).
- [x] W3 (T-19) и deferred T-20…T-24 не начаты.

**Отложено с причиной (не блокирует закрытие W2):**

- [~] Повторяемый тест параллельности трёх сабагентов (T-12 F-2, D-154) —
      только live-probe в отчёте; **B-W2-10** — условие входа W3/T-19.
- [~] Live-egress в операторском окружении (доступ к провайдеру через
      sidecar/proxy) — manual, B-W2-1; структурная изоляция и live-probe
      `internal` подтверждены (D-157/D-159).
- [~] Ротация `GITHUB_PAT` — технический долг **B-9** (D-126).

## 12. Как продолжить с чистого листа

Новая сессия должна прочитать:

1. `AGENTS.md` (в т.ч. §5 — мутации только в копии дерева, D-151);
2. `docs/00-process/state.yaml`;
3. `docs/00-process/decision-log.md` (D-079, D-111, D-122, D-126…D-159);
4. `docs/04-spec/spec.md` (§2.1/§2.2, §4.4, §5.3/§5.4, §6.3…§6.6, §7.3, §8.4,
   §9.3, §10.1/§10.5/§10.6, §11, §12, §14, §15, §16.5);
5. `docs/05-decomposition/decomposition.md` §3.3/§3.4 (T-12…T-19) и §4;
6. этот план;
7. отчёты T-12…T-18: `docs/06-implementation/T-<N>.md` и
   `docs/07-verification/T-<N>.md`.

**Текущая точка:** **W2 `done`** (закрыт 2026-12-07). T-12…T-18 все
`verified`; 1311 тестов с PostgreSQL, `1 deselected` (manual); коммиты
`1577966` (T-15/T-14/T-13/T-16) и `af5a8a6` (T-12/T-17/T-18).
`state.yaml` и `decision-log.md` ведёт оркестратор.

**Что уже сделано:**

- W1 закрыт: T-1…T-11 `verified` (D-114/D-119/D-127), код `59e69da` (D-128).
- Утверждённые spec v1 и декомпозиция (D-076, D-077) не менялись; в W2
  обновились разделы spec §5.4/§6.6/§8.4/§11.3 под D-144 (D-148) и §12.1
  `service=api/worker/poller` (D-152).
- Решения W2: D-129…D-145 (порядок, язык в C, `LOG_FORMAT=json`/`/metrics`,
  GC/purge в sweeper + индексы, caps из настроек, поля §12.1 только в
  лог/метрики, readability fixture-лист, стадии `stage_reporter`, output policy
  D-144/D-145); D-146/D-147/D-148 (T-14 `verified`); D-149 (T-13 `verified`);
  D-150/D-151/D-152 (T-16, инцидент `git checkout` → правило копии дерева);
  D-153/D-154 (T-12 `verified` + follow-up); D-155 (T-17 `verified`);
  D-156/D-157/D-158/D-159 (T-18 `verified`, egress `internal=True`, W2 закрыт).
- Все задачи T-12…T-18 `verified` — см. §3/§7 с evidence.

**Что идёт сейчас:** ничего — W2 закрыт, новых задач в работе нет.

**Что делать дальше:**

1. **W3 / T-19** — независимая приёмка spec (исполнитель `verifier`) — только
   по отдельному решению пользователя. Условие входа: закрыть **B-W2-10**
   (повторяемый тест параллельности сабагентов, T-12 F-2/D-154) либо явно
   принять как manual-проверку с evidence.
2. Перед выходом из разработки — ротация `GITHUB_PAT` (долг B-9, D-126) и
   проверка live-egress B в операторском окружении (sidecar/proxy, B-W2-1).
3. Deferred T-20…T-24 не начинать без отдельного решения.

**Что нельзя трогать:**

- `docs/04-spec/spec.md` и `docs/05-decomposition/decomposition.md` — только
  через deviation + decision log;
- `docs/00-process/state.yaml` и `docs/00-process/decision-log.md` — пишет
  оркестратор;
- `.opencode/` (dev harness) и артефакты фаз вне `reviewer/`;
- `docs/06-implementation/plans/w1-vertical-slice.md` (закрытый план W1);
- deferred T-20…T-24 и W3/T-19 — без отдельного решения;
- `.env` и secret store — не читать, не печатать, не грепать, не
  `source`-ить, не интерполировать (D-112, D-122); `docker compose config`
  запрещён;
- `git checkout`/`git restore`/`git stash` в рабочем дереве — запрещены;
  мутации — только в копии дерева (D-151, AGENTS §5).

**Где evidence:** `docs/06-implementation/T-12.md`…`T-18.md` и
`docs/07-verification/T-12.md`…`T-18.md` (§7); историческое evidence W1 —
`docs/06-implementation/T-1.md`…`T-11.md`, `docs/06-implementation/T-10-control-run.md`,
`docs/07-verification/T-1.md`…`T-11.md`; сводки — §7 этого плана и §7 плана W1.

## 13. Критерии завершения волны/эпика

**Статус волны: `done` (закрыт 2026-12-07).**

- [x] Все задачи §3 в статусе `done` или `verified`; у каждой есть отчёт
      реализации и отчёт проверки. T-15 (D-138), T-14 (D-148), T-13 (D-149),
      T-16 (D-152), T-12 (D-153), T-17 (D-155), T-18 (D-159) — все `verified`;
      `in_progress`/`blocked` среди T-12…T-18 нет.
- [x] Exit criteria §11 W2 выполнены полностью; каждый AC из списка §11 имеет
      evidence-ссылку (см. §7 и отчёты проверок).
- [x] Отклонения и уточнения отражены: D-129…D-159 в §6 и decision log;
      D-140 отменён, D-143 superseded (D-144/D-145), D-W2-3 `resolved` (D-148);
      D-W2-1/D-W2-2 закрыты решениями D-134/D-135.
- [x] Блокеры: B-W2-1/2/3/6/7/8 `resolved`, B-W2-4 `resolved` (D-134);
      B-W2-5 остаётся `deferred` (B-9, D-126); B-W2-9 — принятый риск
      (D-144/D-148); B-W2-10 — follow-up, условие входа W3/T-19 (не блокирует
      закрытие W2).
- [x] План обновлялся после каждой задачи: статусы, текущий фокус, evidence,
      changelog; план позволяет продолжить работу без истории чата.
- [x] Ограничения W2 соблюдены: spec правился только вне этого плана (§5.4/
      §6.6/§8.4/§11.3 — D-148; §12.1 `service` — D-152); W3 (T-19) и deferred
      T-20…T-24 не начаты; кода вне `reviewer/` нет.
- [x] Технический долг зафиксирован: ротация `GITHUB_PAT` — B-9 (D-126);
      повторяемая параллельность сабагентов — **B-W2-10** → T-19; live-egress в
      операторском окружении — manual (B-W2-1).
- [x] Итоговые проверки: **1311 passed** с PostgreSQL, `1 deselected` (manual),
      `ruff`/`format`/`mypy`/`uv lock --check` зелёные; код закоммичен
      (`1577966`, `af5a8a6`).

**Отложено (с пометкой, не блокирует закрытие W2):**

- [~] Повторяемый тест параллельности сабагентов (T-12 F-2, D-154) — B-W2-10,
      условие W3/T-19.
- [~] Live-egress B в операторском окружении (sidecar/proxy) — manual, B-W2-1;
      структурная изоляция и live-probe `internal` подтверждены (D-157/D-159).
- [~] Ротация `GITHUB_PAT` — технический долг B-9 (D-126).
