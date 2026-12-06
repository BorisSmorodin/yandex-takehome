# Декомпозиция — v1

Статус: approved 2026-12-02
Фаза: `decompose` (гейт закрыт; проект в `implement`)
Дата: 2026-12-02

Основание: `docs/04-spec/spec.md` (v1, утверждён 2026-12-02);
`docs/03-scope/scope.md`; `docs/00-process/decision-log.md` D-001…D-080;
`docs/00-process/templates/decomposition.md`, `task.md`, `plan.md`.

## Как читать документ

- `T-N` — задача, которую можно реализовывать и проверять отдельно.
- `E-N` — эпик; `W1/W2/W3` — волны; `Deferred` — не MVP.
- `DoD` — проверяемый результат; `Evidence` — что должно быть приложено.
- `S/M/L` — условная сложность; это не срок.
- Первая волна (W1) — минимальный вертикальный срез: локальный dry-run +
  один реальный PR с `COMMENT` через polling (T-11). T-10 остаётся blocked до
  появления реального PR; T-3 (webhook) остаётся в объёме, но live-проверка идёт
  через polling (D-078).
- W2 завершает поведение spec; W3 — независимая приёмка.
- Deferred-задачи не входят в W1/W2 и не блокируют MVP.

## 1. Эпики

| Эпик | Цель | Границы | Требования spec |
|---|---|---|---|
| E-1 Foundation and configuration | Рабочий каркас `reviewer/`, конфигурация, Compose, PostgreSQL, схема состояния | Без бизнес-логики GitHub/агента | FR-6, FR-18 |
| E-2 GitHub ingress and queue | Webhook, фильтры, dedup, debounce, очередь, polling reconciliation | Без checkout и B | FR-1…FR-5 |
| E-3 Worker, checkout and isolation | Claim/lease, per-run checkout, input, cleanup, read-only mounts | Без анализа PR | FR-6, FR-7 |
| E-4 Review agent and OpenCode runner | B-контейнер, agent config, runner, JSONL, JSON contract, subagents, review policy | Без GitHub write | FR-8…FR-11, FR-13, FR-21 |
| E-5 Publication and output safety | Валидация и публикация `COMMENT`, inline, 422, output policy | Без approve/request changes/replies | FR-12, FR-14, FR-15, FR-20 |
| E-6 Reliability, observability and operations | Retries, recovery, logs, metrics, health, retention, runbook | Без UI/audit/eval | FR-16, FR-19, FR-6 |
| E-7 Acceptance and security | Dry-run, real PR, negative/security tests, независимая приёмка | Проверка, не новая функциональность | FR-17, FR-22; все FR/AC |
| E-8 Deferred capabilities | Replies, approve/request changes, per-repo config, linters sandbox, old comments | Не MVP; отдельные решения | — |

## 2. Волны

| Волна | Цель | Задачи | Exit criteria |
|---|---|---|---|
| W1 Vertical slice | Локальный dry-run + один реальный PR с `COMMENT` через polling | T-1…T-11 | Compose healthy; dry-run artifact; polling T-11 работает; один реальный PR с одним `COMMENT` review; T-10 blocked до P-5; нет PAT в B; checkout чист; evidence |
| W2 Hardening and completeness | Довести поведение до spec | T-12…T-18 | Subagents, caps/language, output policy, retries/recovery, observability, retention, security tests |
| W3 Acceptance | Независимая проверка spec | T-19 | AC-1…AC-26 подтверждены или явно отложены; evidence |
| Deferred | Post-MVP | T-20…T-24 | Не входит в W1–W3; отдельная декомпозиция/план |

**План первой волны:** `plan-id = w1-vertical-slice`.
Путь: `docs/06-implementation/plans/w1-vertical-slice.md` (создан 2026-12-02).
В план входят T-1…T-11; T-10 — blocked до реального PR.
Планы W2/W3 (`w2-hardening`, `w3-acceptance`) создаются позже.

После W3 возможен эксплуатационный Stage 2 (limited allowlist) на втором
репозитории. Это не отдельная кодовая волна и не входит в W1–W3: нужны только
пользовательское включение allowlist и проверка runbook; второй репозиторий не
блокирует W1.

## 3. Задачи

### 3.1. Волна W1 — vertical slice

#### T-1 — Каркас `reviewer/`, конфигурация и tooling

- **Эпик:** E-1. **Волна:** W1. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** создать продуктовый каркас `reviewer/app`, `reviewer/agent`,
  `reviewer/containers`, `reviewer/tests`; Python 3.13 package, typed config,
  pytest/ruff/mypy.
- **Вход:** spec §14, §14.1; D-063, D-064; `reviewer/` accepted.
- **Изменения:** `pyproject.toml`/lock, package layout, config loader, env
  contract, `.env.example` (без секретов), README stub, test config.
- **Тесты:** defaults/overrides, invalid config fail fast, import smoke,
  отсутствие секретов в репозитории.
- **DoD:**
  - [ ] `reviewer/` не пересекается с `.opencode/`.
  - [ ] Конфиг читается из env, секреты не логируются.
  - [ ] `pytest`, `ruff`, `mypy` проходят на каркасе.
- **Evidence:** вывод pytest/ruff/mypy, `tree reviewer/`.
- **Зависимости:** —.

#### T-2 — Compose, PostgreSQL и схема состояния

- **Эпик:** E-1. **Волна:** W1. **Статус:** todo. **Сложность:** L.
- **Исполнитель:** implementer.
- **Цель:** поднять `app` + PostgreSQL 16 + B-образ (placeholder), создать
  миграции `jobs`, `runs`, `webhook_deliveries`, `poll_cursors`, `pr_locks`,
  health endpoint.
- **Вход:** spec §10, §14; D-064, D-073.
- **Изменения:** Compose, Dockerfiles, миграции, repository layer, health.
- **Тесты:** migrate up; unique constraints; claim-ready indexes; health/readiness;
  отсутствие секретов в image; повторный запуск миграций.
- **DoD:**
  - [ ] `docker compose up` даёт healthy app/db.
  - [ ] Схема соответствует spec §10.2.
  - [ ] Миграции идемпотентны; health/ready отвечают.
- **Evidence:** compose logs, migration output, schema dump, health response.
- **Зависимости:** T-1.

#### T-3 — Webhook, фильтры и очередь

- **Эпик:** E-2. **Волна:** W1. **Статус:** todo. **Сложность:** L.
- **Исполнитель:** implementer.
- **Цель:** принять `pull_request` webhook, проверить HMAC, применить фильтры,
  создать job с dedup/debounce/daily cap/supersede и ответить 2xx <10 с.
- **Вход:** spec §1.3, §4.1, §4.3, §4.7, §5.1; FR-1…FR-4; D-052.
- **Изменения:** webhook route, HMAC, фильтры, queue repository, job statuses,
  delivery ID, конфиг allowlist.
- **Тесты:** HMAC/headers/body limit; allowlist/same-repo/action/draft/bot/
  closed; duplicate delivery; dedup key; debounce/supersede; daily cap;
  response codes; 2xx latency.
- **DoD:**
  - [ ] 202/204/400/401/413/503 соответствуют spec §4.1.
  - [ ] Raw payload не сохраняется; delivery ID/dedup работают.
  - [ ] Daily cap и debounce проверены unit/integration.
- **Evidence:** webhook fixtures, pytest, DB rows jobs/deliveries, latency log.
- **Зависимости:** T-2.

#### T-4 — Worker, checkout, input и cleanup

- **Эпик:** E-3. **Волна:** W1. **Статус:** todo. **Сложность:** L.
- **Исполнитель:** implementer.
- **Цель:** worker claim/lease/heartbeat/per-PR lock; checkout head SHA;
  input-файлы; read-only mount; cleanup/sweeper.
- **Вход:** spec §4.3, §9, §10.4; FR-6, FR-7; D-048, D-064.
- **Изменения:** worker loop, lease/lock, checkout manager, input writer,
  cleanup/sweeper, run-root.
- **Тесты:** конкурентный claim; lease expiry; checkout exact SHA; нет
  credentials в `.git`; read-only; `git status` чист; cleanup; disk check.
- **DoD:**
  - [ ] Worker не теряет job при рестарте; lease/heartbeat работают.
  - [ ] Checkout соответствует head SHA; PAT не попадает в checkout/B.
  - [ ] Cleanup идемпотентен; stale run убирается.
- **Evidence:** integration logs, DB job/run rows, `git status`, cleanup report.
- **Зависимости:** T-2 (интерфейс очереди T-3).

#### T-5 — B-контейнер, agent config и permissions

- **Эпик:** E-4. **Волна:** W1. **Статус:** todo. **Сложность:** L.
- **Исполнитель:** implementer.
- **Цель:** B-образ non-root, OpenCode 2.4.2 pinned, продуктовый config dir,
  агент `review-orchestrator`, permissions, env isolation, без PAT.
- **Вход:** spec §7.1–§7.3, §7.6, §11; FR-8, FR-9; D-057, D-059, D-071.
- **Изменения:** Dockerfile B, OpenCode config, agent markdown, skill stub,
  permissions, mounts/network, isolation checks.
- **Тесты:** `debug config`/`debug agents`; нет `.opencode`/AGENTS/global/
  `.claude`; нет PAT; non-root/read-only; egress только Alfagen; контейнер
  стартует.
- **DoD:**
  - [ ] B видит только `/workspace/repo`, `/workspace/input`, config, `/tmp`.
  - [ ] Запрещены shell/edit/execute/webfetch/websearch/external_directory/MCP/
        plugins.
  - [ ] Isolation checks проходят; B не имеет GitHub-токена.
- **Evidence:** debug output, container inspect, security test log.
- **Зависимости:** T-4.

#### T-6 — Runner и JSONL parser

- **Эпик:** E-4. **Волна:** W1. **Статус:** todo. **Сложность:** L.
- **Исполнитель:** implementer.
- **Цель:** запускать `opencode run --standalone --format json` с env/args,
  читать JSONL, сохранять session/usage, таймаут 3300 с, возвращать финальный
  текст.
- **Вход:** spec §7.2, §7.4, §7.5; FR-8, FR-10; D-057, D-075.
- **Изменения:** runner service, process/container exec, JSONL parser, timeout/
  kill, session/usage logging, final text extraction.
- **Тесты:** fixtures `text/tool_use/step_finish/error/retry`; exit 0/1;
  timeout; malformed line; отсутствие финального текста; no secret in logs.
- **DoD:**
  - [ ] JSONL-события парсятся; ошибки классифицируются.
  - [ ] Timeout 3300 с убивает B; общий timeout 3600 с соблюдается.
  - [ ] Session ID/usage фиксируются; секреты не логируются.
- **Evidence:** JSONL fixture output, timeout test, runner log.
- **Зависимости:** T-5.

#### T-7 — Извлечение JSON, schema validation и repair

- **Эпик:** E-4. **Волна:** W1. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** извлечь `BEGIN_REVIEW_JSON`…`END_REVIEW_JSON`, проверить strict
  schema/head/PR/лимиты и выполнить один repair.
- **Вход:** spec §5.2–§5.5, §6.3; FR-10, FR-11, FR-13; D-065, D-066, D-074.
- **Изменения:** parser, Pydantic models, validator, repair prompt, status.
- **Тесты:** valid/invalid/unknown fields; lengths/caps; event/head mismatch;
  repair success/failure; отсутствие маркеров.
- **DoD:**
  - [ ] Валидный JSON принимается; невалидный repair/fail closed.
  - [ ] C не переписывает стиль; ошибки структурированы.
  - [ ] Repair не более 1; после — `failed`.
- **Evidence:** fixtures, validation errors, repair logs.
- **Зависимости:** T-6.

#### T-8 — Publisher, inline и базовая output safety

- **Эпик:** E-5. **Волна:** W1. **Статус:** todo. **Сложность:** L.
- **Исполнитель:** implementer.
- **Цель:** опубликовать один `COMMENT` review; check-then-create; summary как
  body; findings как inline; проверить line/side; 422 fallback; базовая
  редакция/блокировка секретов/PII; no style rewrite/no automation note.
- **Вход:** spec §4.5, §4.6, §8, §11.5; FR-12, FR-14, FR-15, FR-20;
  D-053, D-070, D-074.
- **Изменения:** publisher, GitHub client, position validator, check-then-create,
  basic output scan, pre-publish state checks.
- **Тесты:** mock 201/502/422/401/429; existing review; stale SHA; closed/draft;
  human review; duplicate; redaction.
- **DoD:**
  - [ ] Ровно один `COMMENT` review на head SHA.
  - [ ] 422 не приводит к loop; fallback summary-only.
  - [ ] Hard secret block/soft PII redact; no style/no note.
- **Evidence:** mock API logs, review payload fixtures, DB `review_id`.
- **Зависимости:** T-2, T-3, T-7.

#### T-9 — Dry-run E2E

- **Эпик:** E-7. **Волна:** W1. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** локальный fixture PR → checkout → B → JSON → validation →
  artifact; без записи в GitHub.
- **Вход:** spec §4.7, §16.4; FR-17; D-056.
- **Изменения:** dry-run mode, fixtures, artifact writer, integration tests.
- **Тесты:** happy path; invalid JSON; injection fixture; secret fixture;
  isolation; no GitHub calls/writes.
- **DoD:**
  - [ ] JSON-артефакт создаётся; GitHub не вызывается.
  - [ ] Isolation/secret checks проходят; логи есть.
  - [ ] Dry-run воспроизводим по команде из README.
- **Evidence:** artifact, pytest/integration logs, dry-run transcript.
- **Зависимости:** T-3, T-4, T-5, T-6, T-7, T-8.

#### T-10 — Реальный тестовый PR с `COMMENT`

- **Эпик:** E-7. **Волна:** W1. **Статус:** blocked (нужен реальный PR, Q-18).
- **Сложность:** M. **Исполнитель:** implementer.
- **Цель:** провести live-проверку на `yandex-takehome` через polling (T-11),
  получить один `COMMENT` review и evidence; webhook T-3 остаётся в объёме, но
  не является live-каналом W1.
- **Вход:** spec AC-1, AC-3, AC-4; T-11; prerequisites P-1, P-3, P-4, P-5;
  P-2 не требуется для live-проверки.
- **Изменения:** polling config/allowlist, evidence report; без расширения
  функциональности и без включения webhook как обязательного канала.
- **Тесты:** реальный PR; polling подхватывает PR; review появился; один review;
  нет дублей/секретов; cleanup; logs.
- **DoD:**
  - [ ] PR в `yandex-takehome` получает `COMMENT` review через polling.
  - [ ] Review один; summary присутствует; inline — если есть findings с
        валидной позицией; PAT в B нет.
  - [ ] Evidence: PR URL, review URL, логи, DB row.
- **Evidence:** ссылки на PR/review, логи, run row, polling cursor, cleanup report.
- **Зависимости:** T-9, T-11, P-5. **Блокер:** Q-18 (реальный PR).

### 3.2. Волна W1 — polling (T-11)

#### T-11 — Polling reconciliation

- **Эпик:** E-2. **Волна:** W1. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** polling 60 с + jitter 0–10 с, ETag, cursor/bootstrap 15 мин,
  max 100 PR/repo/цикл; enqueue missing jobs. Это live-канал W1; webhook T-3
  остаётся в объёме, но не обязателен для T-10 (D-078).
- **Вход:** spec §4.2, §5.1; FR-5; AC-9; D-067, D-078.
- **Изменения:** scheduler/poller, cursor repository, GitHub client.
- **Тесты:** 304; new PR; no duplicate; rate limit; bootstrap; allowlist/fork;
  live PR через polling; cursor recovery.
- **DoD:**
  - [ ] Пропущенный webhook PR добирается polling-ом.
  - [ ] Cursor не двигается при ошибке; 304 не создаёт jobs.
  - [ ] AC-9 проходит; T-10 может выполняться через polling.
- **Evidence:** mock logs, cursor rows, polling transcript, webhook-off E2E.
- **Зависимости:** T-3.

### 3.3. Волна W2 — hardening and completeness

#### T-12 — Параллельные read-only сабагенты

- **Эпик:** E-4. **Волна:** W2. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** `review-context`, `review-security`, `review-style` параллельно в
  одном B-контейнере при strict read-only; детерминированная агрегация.
- **Вход:** spec §7.3; FR-8, FR-9; AC-26; D-071.
- **Изменения:** agent configs/prompts, subagent permissions, primary merge/sort/
  dedup; deterministic tie-break.
- **Тесты:** параллельный запуск; нет записи в checkout; `git status` чист;
  повторный запуск даёт тот же порядок; write-attempt → fail closed.
- **DoD:**
  - [ ] Три сабагента работают параллельно в одном B.
  - [ ] Нет shell/edit/execute/network, кроме provider.
  - [ ] AC-26 проходит; primary формирует единственный JSON.
- **Evidence:** JSONL/logs, git status, repeated output hash, AC-26 report.
- **Зависимости:** T-5, T-6, T-7.

#### T-13 — Review policy: caps, severity, language, empty/partial

- **Эпик:** E-4. **Волна:** W2. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** 40/25 caps, severity order/grouping, язык auto/ru/en, empty findings,
  partial review, читаемость.
- **Вход:** spec §6; FR-10, FR-13, FR-21, FR-22; AC-11, AC-12, AC-13, AC-22;
  D-066, D-068.
- **Изменения:** prompt/agent policy, validator/sort/dedup, language detection,
  empty/partial handling, readability fixtures.
- **Тесты:** caps/truncation; severity sort; dedup; empty findings; partial;
  ru/en; no raw JSON/severity table; manual checklist.
- **DoD:**
  - [ ] Caps/severity/language/empty/partial соответствуют spec.
  - [ ] Ручной чек-лист readability проходит на 5 PR.
  - [ ] AC-11/12/13/22 проходят.
- **Evidence:** fixture outputs, ru/en reviews, checklist, pytest.
- **Зависимости:** T-7, T-8, T-10.

#### T-14 — Full output policy

- **Эпик:** E-5. **Волна:** W2. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** hard secrets block, soft PII redact, external URLs/instructions
  block; no style rewrite/no automation note.
- **Вход:** spec §8.4, §11.4; FR-15; AC-16, AC-17; D-070.
- **Изменения:** output scanner/redactor, block path, security logs.
- **Тесты:** synthetic PAT/PEM/AWS/ALFAGEN key; email/phone; external URL;
  instructions; no secret in logs; no note.
- **DoD:**
  - [ ] Hard secret блокирует review; soft PII редактируется.
  - [ ] URL/инструкции блокируются; C не переписывает стиль.
  - [ ] AC-16/17 проходят.
- **Evidence:** synthetic fixture reports, logs, redaction counts.
- **Зависимости:** T-8.

#### T-15 — Retries, fail closed, DLQ и recovery

- **Эпик:** E-6. **Волна:** W2. **Статус:** todo. **Сложность:** L.
- **Исполнитель:** implementer.
- **Цель:** retries 2 transient + 1 repair, fail closed, DLQ, timeout/heartbeat/
  lease recovery, stale SHA/token/allowlist/closed checks.
- **Вход:** spec §4.4, §4.6, §10.4, §13; FR-6, FR-14, FR-19; AC-7, AC-8,
  AC-10, AC-15, AC-24; D-060, D-075.
- **Изменения:** worker/runner/publisher retry logic, statuses, sweeper, checks.
- **Тесты:** 5xx/429/timeout; repair fail; lease expiry/restart; token revoked;
  allowlist removed; PR closed; duplicate.
- **DoD:**
  - [ ] Retries/backoff/DLQ соответствуют spec.
  - [ ] Recovery после рестарта не создаёт дубль.
  - [ ] AC-7/8/10/15/24 проходят.
- **Evidence:** fault-injection logs, status rows, restart transcript.
- **Зависимости:** T-4, T-6, T-8.

#### T-16 — Observability

- **Эпик:** E-6. **Волна:** W2. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer.
- **Цель:** structured logs, metrics, health/ready, run reconstruction; без body/
  diff/секретов.
- **Вход:** spec §12; FR-16; AC-25.
- **Изменения:** logging config/fields, metrics, health endpoints, log redaction.
- **Тесты:** поля; no body/diff/PAT/PII; counters/histograms; reconstruction;
  health/ready.
- **DoD:**
  - [ ] По `run_id` восстанавливается прогон.
  - [ ] Логи не содержат body/diff/секретов/PII.
  - [ ] AC-25 проходит.
- **Evidence:** sample logs, metrics output, reconstruction report.
- **Зависимости:** T-1, T-2, T-3, T-4, T-8.

#### T-17 — Retention, purge и runbook

- **Эпик:** E-6. **Волна:** W2. **Статус:** todo. **Сложность:** S.
- **Исполнитель:** implementer.
- **Цель:** retention 30/7/24, purge; runbook запуска/остановки/config.
- **Вход:** spec §10.6, §12.4, §14; D-069.
- **Изменения:** purge job, docs/runbook, config reference.
- **Тесты:** границы retention; отсутствие body/diff; runbook commands.
- **DoD:**
  - [ ] Retention/purge работают; данные не хранятся дольше.
  - [ ] Runbook позволяет запустить/остановить и найти evidence.
  - [ ] Нет user audit/UI.
- **Evidence:** purge logs, runbook review, config reference.
- **Зависимости:** T-2, T-16.

#### T-18 — Security и negative suite

- **Эпик:** E-7. **Волна:** W2. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** implementer; verifier sign-off в T-19.
- **Цель:** prompt injection, secrets/PII, container/egress, no code execution,
  PAT isolation, negative tests.
- **Вход:** spec §11, §16.5; FR-9, FR-19; AC-16, AC-18, AC-19.
- **Изменения:** security fixtures/tests, hardening fixes; без расширения scope.
- **Тесты:** synthetic injection; secret; container escape; egress; no PAT in B;
  read-only; no shell/edit; logs.
- **DoD:**
  - [ ] AC-16/18/19 проходят.
  - [ ] Нет critical security findings.
  - [ ] Negative-тесты воспроизводимы.
- **Evidence:** security test report, container inspect, logs.
- **Зависимости:** T-5, T-6, T-8, T-12, T-14.

### 3.4. Волна W3 — acceptance

#### T-19 — Независимая приёмка spec

- **Эпик:** E-7. **Волна:** W3. **Статус:** todo. **Сложность:** M.
- **Исполнитель:** verifier.
- **Цель:** независимо проверить AC-1…AC-26, FR-1…FR-22, dry-run, реальный PR,
  security и отсутствие регрессий.
- **Вход:** spec §15, §16; все T-1…T-18; evidence.
- **Изменения:** только verification report; код не меняется.
- **Тесты:** unit/integration/contract/e2e/negative/security; manual readability;
  dry-run; real PR.
- **DoD:**
  - [ ] Все AC подтверждены или явно отложены с причиной.
  - [ ] Все FR покрыты evidence.
  - [ ] Нет секретов/PII/скрытых fallback; отчёт готов.
- **Evidence:** verification report, test logs, PR/review links.
- **Зависимости:** T-1…T-18.

### 3.5. Deferred — post-MVP

#### T-20 — Replies на комментарии

- **Эпик:** E-8. **Статус:** deferred. **Сложность:** L. **Исполнитель:** implementer.
- **Цель:** контракт `purpose=reply`, top-level reply, без resolve thread.
- **Вход:** spec §17.1; D-032, D-040.
- **Изменения:** comment/reply events, thread mapping, reply JSON, публикация.
- **Тесты:** top-level reply; reply на reply; self/bot loop; dedup; rate limit.
- **DoD:** отдельная волна; контракт принят; MVP не затронут.
- **Evidence:** план/отчёт будущей волны.
- **Зависимости:** T-8, T-11.

#### T-21 — Approve / request changes

- **Эпик:** E-8. **Статус:** deferred. **Сложность:** L. **Исполнитель:** implementer.
- **Цель:** политика `APPROVE`/`REQUEST_CHANGES` после COMMENT.
- **Вход:** spec §17.2; D-029, D-046.
- **Изменения:** event policy, branch protection, human review, тест на чужом PR.
- **Тесты:** self-approve; human review; branch protection; no dismiss.
- **DoD:** отдельное решение и план; MVP не затронут.
- **Evidence:** будущий отчёт.
- **Зависимости:** T-8.

#### T-22 — Per-repo configuration

- **Эпик:** E-8. **Статус:** deferred. **Сложность:** M. **Исполнитель:** implementer.
- **Цель:** конфиг языка/правил/порогов на репозиторий, если понадобится.
- **Вход:** spec §17.3; OQ-12.
- **Изменения:** config schema/loading; без MVP.
- **Тесты:** default vs override; invalid config.
- **DoD:** отдельное решение; MVP default-правила сохраняются.
- **Evidence:** будущий отчёт.
- **Зависимости:** T-1, T-13.

#### T-23 — Linters/tests sandbox

- **Эпик:** E-8. **Статус:** deferred. **Сложность:** L. **Исполнитель:** implementer.
- **Цель:** отдельный sandbox для линтеров/тестов без секретов и сети.
- **Вход:** spec §17.4; D-051.
- **Изменения:** отдельный контейнер, resource limits, egress policy.
- **Тесты:** no secrets; network deny; timeout; no host.
- **DoD:** отдельная волна; MVP не исполняет код PR.
- **Evidence:** будущий отчёт.
- **Зависимости:** T-5, T-18.

#### T-24 — Очистка/разрешение старых комментариев

- **Эпик:** E-8. **Статус:** deferred. **Сложность:** M. **Исполнитель:** implementer.
- **Цель:** удаление/resolve старых review/comments и инкрементальный review.
- **Вход:** spec §17.5; R-S1.
- **Изменения:** thread mapping, GraphQL resolve или comment cleanup.
- **Тесты:** old comments; новые коммиты; no duplicates.
- **DoD:** отдельная волна; MVP оставляет старые comments.
- **Evidence:** будущий отчёт.
- **Зависимости:** T-8, T-20.

## 4. Маппинг spec → задачи

### 4.1. FR-1…FR-22

| Требование | Задачи |
|---|---|
| FR-1 | T-3, T-10 |
| FR-2 | T-3, T-8 |
| FR-3 | T-3 |
| FR-4 | T-3 |
| FR-5 | T-11 |
| FR-6 | T-2, T-4, T-15 |
| FR-7 | T-4, T-9 |
| FR-8 | T-5, T-6, T-12 |
| FR-9 | T-5, T-18 |
| FR-10 | T-6, T-7, T-8 |
| FR-11 | T-7 |
| FR-12 | T-8 |
| FR-13 | T-8, T-13 |
| FR-14 | T-8, T-15 |
| FR-15 | T-8, T-14 |
| FR-16 | T-16 |
| FR-17 | T-9 |
| FR-18 | T-1, T-2, T-3, T-8 |
| FR-19 | T-15, T-18 |
| FR-20 | T-8, T-14 |
| FR-21 | T-13 |
| FR-22 | T-13, T-19 |

### 4.2. AC-1…AC-26

| Критерий | Задачи |
|---|---|
| AC-1 | T-3, T-8, T-10 |
| AC-2 | T-3 |
| AC-3 | T-3, T-10 |
| AC-4 | T-3, T-10 |
| AC-5 | T-3 |
| AC-6 | T-3 |
| AC-7 | T-3, T-8, T-15 |
| AC-8 | T-4, T-15 |
| AC-9 | T-11 |
| AC-10 | T-8, T-15 |
| AC-11 | T-8, T-13 |
| AC-12 | T-6, T-13 |
| AC-13 | T-8, T-13 |
| AC-14 | T-7 |
| AC-15 | T-6, T-15 |
| AC-16 | T-5, T-14, T-18 |
| AC-17 | T-8, T-14 |
| AC-18 | T-4, T-5, T-9 |
| AC-19 | T-5, T-18 |
| AC-20 | T-3 |
| AC-21 | T-8, T-14 |
| AC-22 | T-13 |
| AC-23 | T-3, T-8 |
| AC-24 | T-8, T-15 |
| AC-25 | T-16 |
| AC-26 | T-12 |

Проверка: FR-1…FR-22 и AC-1…AC-26 имеют хотя бы одну задачу; пустых
требований нет.

## 5. Порядок, критический путь и параллельность

### 5.1. Критический путь W1

Сборочный путь до dry-run:

`T-1 → T-2 → T-4 → T-5 → T-6 → T-7 → T-8 → T-9`

Live-путь через polling:

`T-2 → T-3 → T-11 → T-10`

T-10 ждёт T-9, T-11 и P-5 (реальный PR). T-3 остаётся в объёме, но не является
live-каналом T-10. T-10 blocked до появления PR; без P-5 W1 доходит до T-9 и
T-11, но exit не закрывает.

### 5.2. Параллельность

- После T-2: T-3 и T-4 можно вести параллельно.
- После T-3: T-11 можно вести параллельно с T-4…T-9.
- После T-4: T-5; T-6 после T-5; T-7 после T-6.
- T-8 после T-3 и T-7; T-9 после T-3…T-8; T-10 после T-9, T-11 и P-5.
- W2: T-12, T-15, T-16 можно начинать параллельно после W1; T-12 после
  T-5/T-6/T-7; T-13 после T-7/T-8/T-10; T-14 после T-8; T-18 после
  T-5/T-6/T-8/T-12/T-14; T-17 после T-16; T-19 после всех.
- T-12 и T-14 — общие предпосылки T-18; T-18 — предпосылка T-19.
- Не параллелить: T-1/T-2 (фундамент), T-6/T-7 (контракт JSON), T-8/T-9
  (публикация и E2E), T-10 (live PR), T-19 (финальная приёмка).

### 5.3. Блокирующие задачи

- T-1, T-2 блокируют всё.
- T-5, T-6, T-7 блокируют T-8/T-9/T-10 и W2-агентные задачи.
- T-8 блокирует T-9/T-10 и T-19.
- T-11 блокирует live-проверку T-10; T-10 blocked до P-5 и блокирует W1 exit.
- T-18 блокирует T-19; T-19 — гейт W3.

## 6. Prerequisites (не задачи)

| ID | Prerequisite | Зачем | Проверка до старта |
|---|---|---|---|
| P-1 | GitHub PAT Романа с доступом к `yandex-takehome` и правом review/comment | T-3/T-8/T-10 | `GET /user`, права repo; пробный COMMENT |
| P-2 | Repository webhook + secret или доступный tunnel | T-3 (webhook code); не обязателен для T-10, live идёт через polling T-11 | Настройка webhook/tunnel; не блокирует W1 live-check |
| P-3 | `alfagen` endpoint, модель `VIP-EVC-DeepSeek-V4.1-Flash`, ключ в secret store | T-5/T-6 | Проверка доступности модели; fallback off |
| P-4 | Docker/Compose host с доступом к Docker socket для C app; принятый риск D-079 | T-2/T-5 | `docker compose up`; B-контейнер стартует |
| P-5 | Реальный non-draft same-repo PR в `yandex-takehome` для T-10; желательно с изменённой строкой и известным замечанием для inline. **Сейчас отсутствует** | T-10 (blocked) | PR создан; head SHA известен; есть diff |
| P-6 | Сетевой доступ C к GitHub API и B к Alfagen | T-3/T-5/T-6 | Проверка egress/endpoint |
| P-7 | Секреты не в репозитории; `.env`/secret store | Все | `.env` в `.gitignore`; скан |
| P-8 | PR другого пользователя для approve-проверки | T-21 (deferred) | Не блокирует W1/W2 |

T-11 (polling) уже входит в W1 как live-канал; T-3 (webhook) остаётся в объёме,
но не обязателен для T-10 (D-078). Если P-5 нет, T-10 блокируется, но T-1…T-9 и
T-11 остаются выполнимыми; W1 exit ждёт реальный PR.

## 7. Риски декомпозиции

| ID | Риск | Влияние | Митигация / проверка |
|---|---|---|---|
| RD-1 | OpenCode 2.4.2/JSONL/skills ведут себя не так, как в spec | T-5/T-6/T-7 блокируются | Ранний spike в T-5/T-6; fixtures; pin; fallback на инструкцию без skill |
| RD-2 | Нет прав на webhook/tunnel | T-3 не проверяется live; T-10 не зависит от webhook | T-11 в W1 как live-канал; T-3 остаётся кодом; P-2 не блокирует T-10 |
| RD-3 | Alfagen endpoint/ключ недоступны | B не работает | P-3; fail closed; проверка до T-5 |
| RD-4 | Docker socket/C app слишком широкая привилегия | Security risk; принят D-079 | T-5/T-18; B без socket; C trusted boundary; риск прототипа |
| RD-5 | check-then-create неоднозначен (human review/5xx) | T-8/T-15 fail closed | Тесты 502/существующий review; ambiguity → fail closed |
| RD-6 | Caps/readability не проходят на реальных PR | T-13/T-19 не закрываются | Ранний T-10; manual checklist; prompt tuning |
| RD-7 | W1 критический путь длинный (T-1…T-11), T-10 ждёт PR | Поздняя live-интеграция | T-3/T-4/T-11 параллельно; T-9 сразу после T-8; не расширять W1 |
| RD-8 | Нет реального PR P-5 | T-10 blocked; W1 exit не закрывается | T-1…T-9 и T-11 остаются выполнимыми; PR подготовить до T-10 |
| RD-9 | Deferred scope creep | W1 раздувается | E-8/T-20…T-24 не входят в W1/W2; отдельные планы |
| RD-10 | PAT identity/self-approve | Approve нельзя проверить на своём PR | T-21 deferred; COMMENT не зависит |

**Проверить до старта:** spec v1 утверждён (D-076); декомпозиция утверждена
(D-077); D-063…D-080 accepted; P-1…P-5 определены (P-5 пока отсутствует);
`reviewer/` свободен; worktree чист; план `w1-vertical-slice` создан 2026-12-02.

## 8. Живой план первой волны

- **plan-id:** `w1-vertical-slice`
- **Путь:** `docs/06-implementation/plans/w1-vertical-slice.md` (создан 2026-12-02)
- **Задачи:** T-1…T-11; T-10 — blocked до реального PR (Q-18)
- **Цель:** локальный dry-run + один реальный PR с `COMMENT` через polling
- **Планируемый владелец:** `planner`; исполнитель — `implementer`
- **Статус:** план создан; текущий фокус T-1; реализация начинается.

План W1 содержит: цель/границы, ссылки на spec/decomposition/decision log,
статусы T-1…T-11, текущий фокус, блокеры P-1…P-7/Q-18, evidence, changelog и
блок «Как продолжить с чистого листа».

## 9. QD — resolved

| ID | Вопрос | Решение | Статус |
|---|---|---|---|
| QD-1 | Webhook или polling для live-проверки W1 | T-11 polling входит в W1 как live-канал; T-3 webhook остаётся в объёме, но live-проверка через polling (D-078) | resolved |
| QD-2 | Реальный PR для T-10 | Реального PR пока нет; T-10 blocked до появления non-draft same-repo PR (Q-18/P-5) | resolved: T-10 blocked |
| QD-3 | Docker socket для C app | Принят с риском для прототипа; B без socket (D-079) | resolved |
| QD-4 | Сколько реальных PR нужно для W1 exit | Одного достаточно; после него W1 exit | resolved |
| QD-5 | Утверждение декомпозиции | Утверждена 2026-12-02; гейт `decompose` закрыт (D-077) | resolved |

## 10. Гейт декомпозиции

- [x] Все FR-1…FR-22 и AC-1…AC-26 имеют задачи.
- [x] W1 даёт dry-run + один реальный PR с COMMENT через polling.
- [x] W2 закрывает остальное поведение spec.
- [x] W3 — независимая приёмка.
- [x] Deferred T-20…T-24 явно вне MVP.
- [x] Prerequisites P-1…P-5 определены; P-5 пока отсутствует (T-10 blocked).
- [x] План `w1-vertical-slice` создан 2026-12-02.
- [x] Открытых QD нет; Q-18 (реальный PR) — внешний блокер T-10, не декомпозиции.

## Приложение А. Сводка задач

| ID | Эпик | Волна | Задача | Сложность | Исполнитель | Зависимости |
|---|---|---|---|---|---|---|
| T-1 | E-1 | W1 | Каркас `reviewer/`, конфиг, tooling | M | implementer | — |
| T-2 | E-1 | W1 | Compose, PostgreSQL, схема | L | implementer | T-1 |
| T-3 | E-2 | W1 | Webhook, фильтры, очередь | L | implementer | T-2 |
| T-4 | E-3 | W1 | Worker, checkout, cleanup | L | implementer | T-2 |
| T-5 | E-4 | W1 | B-контейнер, agent config | L | implementer | T-4 |
| T-6 | E-4 | W1 | Runner, JSONL parser | L | implementer | T-5 |
| T-7 | E-4 | W1 | JSON validation, repair | M | implementer | T-6 |
| T-8 | E-5 | W1 | Publisher, inline, базовая safety | L | implementer | T-2, T-3, T-7 |
| T-9 | E-7 | W1 | Dry-run E2E | M | implementer | T-3…T-8 |
| T-10 | E-7 | W1 | Реальный PR с COMMENT (blocked до P-5) | M | implementer | T-9, T-11, P-5 |
| T-11 | E-2 | W1 | Polling reconciliation (live-канал W1) | M | implementer | T-3 |
| T-12 | E-4 | W2 | Параллельные сабагенты | M | implementer | T-5, T-6, T-7 |
| T-13 | E-4 | W2 | Caps, severity, language, empty/partial | M | implementer | T-7, T-8, T-10 |
| T-14 | E-5 | W2 | Full output policy | M | implementer | T-8 |
| T-15 | E-6 | W2 | Retries, fail closed, DLQ, recovery | L | implementer | T-4, T-6, T-8 |
| T-16 | E-6 | W2 | Observability | M | implementer | T-1, T-2, T-3, T-4, T-8 |
| T-17 | E-6 | W2 | Retention, runbook | S | implementer | T-2, T-16 |
| T-18 | E-7 | W2 | Security/negative suite | M | implementer | T-5, T-6, T-8, T-12, T-14 |
| T-19 | E-7 | W3 | Независимая приёмка | M | verifier | T-1…T-18 |
| T-20 | E-8 | Deferred | Replies | L | implementer | T-8, T-11 |
| T-21 | E-8 | Deferred | Approve/request changes | L | implementer | T-8 |
| T-22 | E-8 | Deferred | Per-repo config | M | implementer | T-1, T-13 |
| T-23 | E-8 | Deferred | Linters sandbox | L | implementer | T-5, T-18 |
| T-24 | E-8 | Deferred | Очистка старых комментариев | M | implementer | T-8, T-20 |

## Приложение Б. Что проверить перед стартом W1

1. `docs/04-spec/spec.md` утверждён; D-063…D-080 accepted.
2. P-1…P-5 определены; P-2 не обязателен для live-check; P-5 пока отсутствует.
3. `reviewer/` не пересекается с `.opencode/`.
4. `w1-vertical-slice` создан из шаблона и содержит T-1…T-11; T-10 blocked.
5. W1: T-1…T-11; W2: T-12…T-18; Deferred: T-20…T-24 не расширяют scope.
6. Evidence для T-10 будет содержать PR/review URLs, polling cursor, логи и DB row.
