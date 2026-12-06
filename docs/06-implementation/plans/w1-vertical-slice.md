# План волны/эпика — `w1-vertical-slice`

Статус: done
Фаза: `implement`
Волна/эпик: W1 — vertical slice
Владелец: `planner`
Текущий исполнитель: — (W1 закрыт 2026-12-06; следующий шаг — W2 по решению
пользователя)
Дата создания: 2026-12-02
Последнее обновление: 2026-12-06

## 1. Цель и границы

**Цель W1:** получить минимальный рабочий вертикальный срез:

`PR в yandex-takehome → polling (T-11) → durable queue → B → JSON → C
валидирует и публикует один COMMENT review`.

W1 считается завершённой после:

- локального dry-run (T-9) с JSON-артефактом и без записи в GitHub;
- одного реального non-draft same-repo PR в `yandex-takehome`, полученного
  через polling, с одним `COMMENT` review (T-10);
- evidence: PR/review URLs, логи, DB row, polling cursor, cleanup report.

Статус: **W1 закрыт 2026-12-06** по функциональным критериям. Все три условия
выполнены, T-10 принят verifier-ом (`APPROVE`, D-125) и подтверждён
контрольным прогоном `2026-12-06` (head `13902aa` → job `7d1b242e` → run
`0df9dbdf` → review `6211442827`, D-127;
`docs/06-implementation/T-10-control-run.md`). Единственный невыполненный
пункт §11 — ротация `GITHUB_PAT` — переведён в технический долг (D-126, B-9).

**Входит:** T-1…T-11; `T-3` (webhook) остаётся в объёме, но live-проверка
W1 идёт через polling `T-11` (D-078). `T-10` выполнен live `2026-12-03`
(PR #1, run `300c6c1e`, review `6160814110`, D-114/D-119) и принят
verifier-ом (`APPROVE`, D-125, раунд 10); F-1…F-32 закрыты; контрольный
прогон `2026-12-06` — D-127.

**Не входит:** T-12…T-18 (W2), T-19 (W3), deferred T-20…T-24; approve/request
changes, replies, per-repo config, linters sandbox, UI, audit, eval.

## 2. Источники истины

- spec: `docs/04-spec/spec.md` (v1, approved 2026-12-02)
- декомпозиция: `docs/05-decomposition/decomposition.md` (approved 2026-12-02)
- decision log: `docs/00-process/decision-log.md` D-001…D-127
- state: `docs/00-process/state.yaml`
- предыдущие планы/отчёты: нет (первый план реализации)

Ключевые решения: D-063…D-075 accepted; D-076 spec approved; D-077
decomposition approved; D-078 polling live-канал W1; D-079 Docker socket risk
accepted; D-080 T-10 blocked до реального PR; D-107 polling pagination/cap;
D-109 canonical images; D-110 PR #1; D-111/D-113 CA bundle Alfa-Bank;
D-112 secrets policy; D-114 live-успех T-10; D-115 `safe.directory`;
D-116 entrypoints/enum-сравнения; D-117 пересборка B-образа; D-118 CA
create-failure классификация; D-119 live-персистенс подтверждён; D-120
verifier T-10 NEEDS_WORK (F-1…F-5); D-121 вердикты раундов 2–4; D-122 ротация
`GITHUB_PAT` и ужесточение контракта секретов; D-123 вердикт раунда 5;
D-124 вердикты раундов 6–9; D-125 T-10 `APPROVE` (раунд 10); **D-126 ротация
`GITHUB_PAT` отложена — технический долг, W1 закрывается по функциональным
критериям; D-127 контрольный прогон W1 (`13902aa`).**

## 3. Задачи

| ID | Задача | Зависимости | Статус | Evidence |
|---|---|---|---|---|
| T-1 | Каркас `reviewer/`, конфиг, tooling | — | verified | `docs/07-verification/T-1.md`, `docs/06-implementation/T-1.md` |
| T-2 | Compose, PostgreSQL, схема, migrations | T-1 | verified | `docs/07-verification/T-2.md`, `docs/06-implementation/T-2.md` |
| T-3 | Webhook, фильтры, очередь (код остаётся; live через polling) | T-2 | verified | `docs/07-verification/T-3.md`, `docs/06-implementation/T-3.md` |
| T-4 | Worker, checkout, input, cleanup | T-2 | verified | `docs/07-verification/T-4.md`, `docs/06-implementation/T-4.md` |
| T-5 | B-контейнер, agent config, permissions | T-4 | verified | `docs/07-verification/T-5.md`, `docs/06-implementation/T-5.md` |
| T-6 | Runner, JSONL parser | T-5 | verified | `docs/07-verification/T-6.md`, `docs/06-implementation/T-6.md` |
| T-7 | JSON extraction/validation/repair | T-6 | verified | `docs/07-verification/T-7.md`, `docs/06-implementation/T-7.md` |
| T-8 | Publisher, inline, базовая output safety | T-2, T-3, T-7 | verified | `docs/07-verification/T-8.md`, `docs/06-implementation/T-8.md` |
| T-9 | Dry-run E2E | T-3…T-8 | verified | `docs/07-verification/T-9.md`, `docs/06-implementation/T-9.md` |
| T-11 | Polling reconciliation (live-канал W1) | T-3 | verified | `docs/07-verification/T-11.md`, `docs/06-implementation/T-11.md` |
| T-10 | Реальный PR с `COMMENT` через polling | T-9, T-11, P-5 | verified | `docs/07-verification/T-10.md` (APPROVE, D-125, раунд 10), `docs/06-implementation/T-10.md`; контрольный прогон 2026-12-06 — `docs/06-implementation/T-10-control-run.md` (D-127); PR https://github.com/BorisSmorodin/yandex-takehome/pull/1, run `0df9dbdf` → review `6211442827` (ранее run `300c6c1e` → review `6160814110`) |

Допустимые статусы: `todo`, `in_progress`, `blocked`, `done`, `verified`,
`skipped` (с причиной).

## 4. Текущий фокус

- **Фокус:** W1 **закрыт** 2026-12-06. Реализации, проверок и fix round-ов по W1
  больше нет; T-1…T-11 `verified`, T-10 — `APPROVE` (D-125) + контрольный прогон
  (D-127).
- **Статус findings:** закрыты F-1…F-32. Открытых находок по коду, тестам,
  spec, live-evidence и документации нет.
- **Исполнитель:** —.
- **Вердикты verifier-а:** раунды 1–9 — `NEEDS_WORK`/`BLOCKED`; начиная с
  раунда 6 замечания касались только документации (F-24…F-32, D-124) и не
  затрагивали код, тесты, spec или live-evidence. Раунд 10 — `APPROVE` (D-125),
  новых findings нет.
- **Что закрыто по fix round-ам:**
  - round 1: F-1 (план, MAJOR), F-2 (CA-атрибуция строго по CA host path),
    F-3 (усиленный entrypoint-тест), F-4 (§7.2 TLS-env), F-5 (шапка spec);
  - round 2: F-6 (образ `reviewer-app:local` пересобран, md5 сверены; 921 тест),
    F-7 (evidence fix-2/fix-3 разделён), F-8 (spec §9.2), F-9 (`proposed`
    в spec и D-011), F-10 (`T-10.md` §2.1 — курсор);
  - round 3: F-11 (план), F-12…F-14 (курсор, диапазоны строк, `D-058`);
  - round 4: F-16…F-19 (§12/state, диапазон decision log, Q-43, шапка отчёта);
  - round 5: F-20…F-23 (§7/§11, нумерация раундов, D-123);
  - round 6: F-24, F-25, F-27 (следующий раунд, диапазон `D-123`, сводка);
  - round 7: F-26 (порядок changelog), F-28 (единый диапазон findings),
    F-29…F-32 (сводка раундов, changelog, атрибуция, «Фокус»).
- **Контрольный прогон (2026-12-06, D-127):** head `13902aa` → job `7d1b242e`
  → run `0df9dbdf` → review `6211442827` (`COMMENTED`, 6 inline).
  `review_id`/`published_at` персистятся, `review_complete=true`, `error_code`
  пуст; `jobs done=4`, `pr_locks=0`, run-каталоги пусты. Ревью нашло
  заложенные дефекты и дополнительно `float` size, проходящий guard; ложных
  срабатываний нет. Отчёт: `docs/06-implementation/T-10-control-run.md`.
- **Проверки (2026-12-06):** 921 тест с PostgreSQL; `ruff`/`format`/`mypy`/
  `uv lock --check` зелёные; образы `reviewer-app:local` и `reviewer-b:2.4.2`
  соответствуют актуальным исходникам.
- **Live-история (D-114/D-119/D-127):** live-прогон выполнен четыре раза на
  PR #1 (`live-review-probe` → `main`): reviews `6160324349` (commit `310de66`,
  4 inline), `6160504444` (`5b5dd90`, 5 inline), `6160814110` (`d7392e6`,
  7 inline, run `300c6c1e`) и `6211442827` (`13902aa`, 6 inline, run
  `0df9dbdf`).
- **T-1…T-11:** все `verified` (APPROVE); evidence — отчёты T-1…T-11 в §7 и
  `T-10-control-run.md`.
- **Отложено:** ротация `GITHUB_PAT` — технический долг **B-9** (D-126);
  W1 из-за него не блокируется.
- **PR #1:** остаётся **открытым** как стенд для последующих прогонов (D-126);
  fixture `live_review_probe/` не удаляется, PR не мержится.
- **Параллельно:** нет. **W2 не начата** — старт только по отдельному решению
  пользователя.
- **Следующий шаг:** решение пользователя о старте W2 (T-12…T-18); для этого
  создаётся новый живой план из шаблона `docs/00-process/templates/plan.md`.
  Ротация `GITHUB_PAT` (B-9) выполняется вне рамок W1 перед выходом из
  разработки.

## 5. Блокеры и открытые вопросы

| ID | Тип | Описание | Кто решает | Статус |
|---|---|---|---|---|
| B-1 | blocker | T-10: PR #1 — non-draft same-repo `live-review-probe` → `main`; https://github.com/BorisSmorodin/yandex-takehome/pull/1 (D-110) | пользователь | resolved |
| B-2 | dependency | P-1 PAT: получен и проверен live — ревью и комментарии успешно опубликованы от имени Романа (reviews `6160324349`/`6160504444`/`6160814110`) | пользователь | resolved |
| B-3 | dependency | P-3 Alfagen: ключ получен, модель `VIP-EVC-DeepSeek-V4.1-Flash` ответила; TLS к `alfagen.moscow.alfaintra.net` проходит после CA bundle (D-111/D-113); три live-прогона дали валидный JSON | пользователь | resolved |
| B-4 | dependency | P-4 Docker/Compose и socket: canonical builds `reviewer-app:local`/`reviewer-b:2.4.2` + probe (`DOCKER_GID=0`); риск D-079 | пользователь/implementer | resolved |
| B-5 | dependency | P-7 секреты: `GITHUB_PAT`/`ALFAGEN_API_KEY` заполнены только в gitignored `reviewer/containers/.env`; в репозитории, логах и образе B секретов нет (verifier T-10 §3.7) | пользователь | resolved |
| B-6 | note | P-2 webhook не обязателен для live-check W1; T-3 остаётся кодом | — | resolved |
| B-7 | note | T-11 polling включён в W1 как live-канал (QD-1/D-078) | — | resolved |
| B-8 | note | Временный PR #1 (`live-review-probe`) **оставлен открытым как стенд** для последующих live-прогонов (D-126); fixture `live_review_probe/` не удаляется, PR не мержится (D-110, Q-T10-5). Блокером не является | пользователь | deferred (D-126) |
| B-9 | tech debt | Ротация `GITHUB_PAT` отложена пользователем до окончания разработки: токен задействован в MCP и других системах, частая ротация дороже ожидаемого риска (D-122, D-126). Контракт D-122 (не печатать/грепать/интерполировать секреты) остаётся в силе для всех ролей; риск ограничен уже случившимся инцидентом | пользователь | deferred (D-126) |

Открытых блокеров нет: W1 **закрыт** 2026-12-06 по функциональным критериям.
live-прогон T-10 выполнен (D-114/D-119) и принят verifier-ом (`APPROVE`,
D-125), подтверждён контрольным прогоном (D-127); все внешние зависимости
(PAT, Alfagen key, PR, образы, секреты) получены и проверены. T-3 не влиял на
T-10: live-проверка шла через T-11 polling; webhook может быть проверен
отдельно, W1 exit от него не зависит. Остаточные пункты переведены в статус
`deferred`: ротация `GITHUB_PAT` — технический долг B-9 (D-126), PR #1 —
стенд по D-126 (B-8).

## 6. Отклонения от декомпозиции/spec

| ID | Что изменено | Причина | Решение | Статус |
|---|---|---|---|---|
| D-W1-1 | T-11 polling перенесён в W1 | QD-1; webhook/tunnel не обязателен для live-check | D-078; decomposition обновлена | accepted |
| D-W1-2 | T-10 выполняется через polling, не webhook | QD-1/D-078 | T-3 остаётся кодом; live через T-11 | accepted |
| D-W1-3 | T-10 blocked до реального PR | QD-2/D-080; PR пока нет | D-080; W1 exit ждал P-5 | accepted/resolved (PR #1 создан и использован; P-5 и Q-18 закрыты) |
| D-W1-4 | C app получает Docker socket | QD-3; запуск ephemeral B | D-079; риск принят для прототипа | accepted |
| D-T2-1 | B placeholder не создаётся в T-2; образ/B-контейнер перенесён в T-5 | T-2 фокусируется на Compose/Postgres/схеме; B требует agent config | T-5; W1 exit не затронут | resolved/known |
| D-T2-2 | Repository layer в T-2 минимальный | Нужен только для миграций/health; queue/worker layer — T-3/T-4 | T-3/T-4 | resolved/known |
| D-T3-1 | `QueueService.enqueue` поддерживает `delivery_id=None` и `trigger=polling` как интерфейс для T-11 | Polling должен использовать тот же dedup/supersede/cap; сам polling не реализован | T-11 | known |
| D-T3-2 | Daily cap использует status/opencode-маркеры вместо отдельного поля «reached running» | В схеме spec §10.2 нет такого поля; T-3 фиксирует контракт | T-4/T-6 должны выставлять маркеры (Q-T3-1) | known |
| D-T3-3 | Compose/примеры allowlist переведены на полный lower-case тестовый repo | Bare spec default не матчится с full name и молчал бы в live | README/Compose обновлены; live config — T-10 | resolved |
| D-T4-1 | Lease recovery: `preparing` run можно вернуть в `queued`; `running`/`validating`/`repairing`/`publishing` → `failed`/`dead_letter`, без retry и terminal→active (D-087) | Verifier F-2; нельзя повторять B после старта | D-087; T-4/T-11 | accepted/resolved |
| D-T4-2 | Worker не включён в Compose | T-4 меняет worker/checkout; wiring процессов — T-5/T-6/T-9 | T-5/T-6/T-9 | accepted/known |
| D-T4-3 | Container sweeper не реализован | B отсутствует до T-5 | T-5/T-15 | accepted/known |
| D-T4-4 | `pr_locks` cleanup не удаляет lock живого claimed job | Иначе возможен параллельный run на PR при опоздавшем heartbeat | README/отчёт T-4 | resolved |
| D-087 | Lease recovery policy: `preparing` requeue; started run fail without retry | Verifier F-2 | D-087 accepted; T-4/T-11 | accepted/resolved |
| D-088 | Daily cap считает `runs.started_at IS NOT NULL`, а не только status | Verifier F-6 | D-088 accepted; T-4 | accepted/resolved |
| D-107 | Polling: до 10 страниц/1000 open PR за цикл; cap 100 новых jobs/repo/cycle; page 11+ deferred, не full backfill. Superseded-current-SHA recovery независим от list/ETag/cursor: сканирует локальные superseded jobs, GET PR metadata, reopen-only при current head SHA/open/not draft/not merged/same-repo, daily cap, без `review_id`/active run; работает даже при 304; cursor/ETag не двигаются | D-107 accepted; spec §4.2 | T-11 | accepted |
| D-W1-5 | CA внутреннего Alfa-Bank для B: `B_CA_CERT_HOST_PATH` (bind source) + `B_CA_CERT_CONTAINER_PATH` (worker-visible) + override `containers/compose.ca.yaml`; PEM вне репозитория; без переменных — 3 mount / 2 env | Live T-10: `SSL_connect certificate verify failed`; D-111/D-113 | spec §9.2/§14; runner/worker | accepted |
| D-W1-6 | `safe.directory` ровно для run-репозитория через `GIT_CONFIG_*`; `*`/`RUN_ROOT` запрещены, в `.git/config` не пишется | Live T-10: `dubious ownership` rc=128 после `lock_down`; D-115 | checkout | accepted |
| D-W1-7 | Entrypoints `app.worker_entry`/`app.poller_entry`; сравнения enum по значению; `python -m app.worker` fail-loud | Live T-10: дублированный модуль терял `review_id`/`published_at`; D-116 | compose, worker, executor, poller | accepted |
| D-W1-8 | CA create-failure классифицируется как CONFIG без retry; CA-пути в redaction; текст preflight нейтрален | Verifier F-2/F-4 предыдущего раунда; D-118 | runner | accepted (F-2 закрыт: атрибуция сужена до CA host path) |

Known follow-ups: Q-T3-1 → T-4/T-6; Q-T3-6/Q-T3-7 → T-4/T-11.
Atomic ownership (F-1) и residual cleanup race исправлены; F-1…F-8 закрыты.
Symlink safety (F-3) исправлена; README-формулировка уточнена. Verifier report:
`docs/07-verification/T-4.md` (APPROVE).

Других отклонений от spec/decomposition нет.

## 7. Evidence

T-1…T-11 verified (APPROVE). T-10 live-прогон выполнен, fix round 1–7 закрыты
(F-1…F-32), финальный вердикт verifier-а — `APPROVE` (D-125, раунд 10);
отчёт проверки — §61-§65. Контрольный прогон 2026-12-06 (D-127) подтвердил
конвейер на свежем head `13902aa` — `docs/06-implementation/T-10-control-run.md`.

| Задача | Ожидаемое evidence | Ссылка |
|---|---|---|
| T-1 | Отчёт реализации и verification | `docs/06-implementation/T-1.md`, `docs/07-verification/T-1.md` |
| T-2 | Compose, migrations, schema, health | `docs/06-implementation/T-2.md`, `docs/07-verification/T-2.md` |
| T-3 | Webhook, filters, queue, tests | `docs/06-implementation/T-3.md`, `docs/07-verification/T-3.md` |
| T-4 | Worker, checkout, input, cleanup | `docs/06-implementation/T-4.md`, `docs/07-verification/T-4.md` |
| T-5 | B-контейнер, agent config, permissions | `docs/06-implementation/T-5.md`, `docs/07-verification/T-5.md` |
| T-6 | Runner, JSONL parser | `docs/06-implementation/T-6.md`, `docs/07-verification/T-6.md` |
| T-7 | JSON extraction/validation/repair | `docs/06-implementation/T-7.md`, `docs/07-verification/T-7.md` |
| T-8 | Publisher, inline, базовая output safety | `docs/06-implementation/T-8.md`, `docs/07-verification/T-8.md` |
| T-9 | Dry-run E2E, artifact, transcript | `docs/06-implementation/T-9.md`, `docs/07-verification/T-9.md` |
| T-11 | polling cursor/logs, webhook-off E2E | `docs/06-implementation/T-11.md`, `docs/07-verification/T-11.md` |
| T-10 | PR URL, review URLs, логи, DB row, polling cursor, cleanup | `docs/06-implementation/T-10.md`, `docs/06-implementation/T-10-control-run.md`, `docs/07-verification/T-10.md` (APPROVE, D-125, §61-§65); PR: https://github.com/BorisSmorodin/yandex-takehome/pull/1 |

Детали T-10 (live, D-114/D-119) и контрольный прогон (D-127):

| Что | Значение |
|---|---|
| PR | https://github.com/BorisSmorodin/yandex-takehome/pull/1 (`live-review-probe` → `main`, non-draft, same-repo); head `d7392e6` (приёмка) и `13902aa` (контрольный прогон) |
| Reviews | `6160324349` (commit `310de66`, 4 inline) — https://github.com/BorisSmorodin/yandex-takehome/pull/1#pullrequestreview-6160324349<br>`6160504444` (`5b5dd90`, 5 inline) — …#pullrequestreview-6160504444<br>`6160814110` (`d7392e6`, 7 inline) — …#pullrequestreview-6160814110<br>`6211442827` (`13902aa`, 6 inline, контрольный прогон 2026-12-06) — …#pullrequestreview-6211442827 |
| Финальный run (приёмка) | `300c6c1e-f8c9-47e9-a575-44f11f1f92fe`, `status=published`, `error_code=NULL`, `review_complete=t` |
| Контрольный run (D-127) | `0df9dbdf-09b1-4cee-a7ce-22cab52c20c9`, `status=published`, `review_id=6211442827`, `published_at=2026-12-06 15:19:44+00`, `review_complete=t`, `error_code=NULL`; `tokens=18236/3681`, `checkout=1957 ms`, `opencode=75746 ms`, `publication=4033 ms` |
| DB row | `review_id=6160814110`, `review_url=…/pull/1#pullrequestreview-6160814110`, `published_at=2026-12-02 23:20:48+00`; `tokens_input=130151`, `tokens_output=4059`, `checkout_ms=1814`, `opencode_ms=73910`, `publication_ms=4674`, `wall_time_ms=78618` |
| Polling cursor | `borissmorodin/yandex-takehome`, `last_seen_updated_at = 2026-12-02 23:20:48+00`; лог `cursor=23:18:30` — значение, записанное циклом `23:19:26` (создал job), `23:20:48` — значение, записанное циклом `23:21:32` после `deduplicated=1`; `last_polled_at` растёт на каждом цикле (на момент final-проверки `2026-12-03 00:59:24+00`), см. `T-10.md` §2.1; ETag `W/"883b17…"`, `last_error=NULL`; `webhook_deliveries=0` (live через polling); контрольный прогон: цикл `15:18:22` создал job `7d1b242e`, следующий цикл — `304 Not Modified`, курсор не двигался |
| Cleanup | приёмка: `jobs done=3` (failed=0, dead_letter=0); контрольный прогон: `jobs done=4` (failed=0); `pr_locks=0`, `reviewer/runs` пуст, контейнеров `label=reviewer-run` нет |
| Качество | Ревью нашло заложенный дефект `chunk_findings` (срез `start : start + size - 1`); inline попадают в изменённые строки диффа. Контрольный прогон дополнительно нашёл `float` size, проходящий guard `size < 1`; ложных срабатываний нет |
| Проверки | 921 тест с PostgreSQL; `ruff`/`format`/`mypy`/`uv lock --check` зелёные (приёмка 2026-12-03 и контрольный прогон 2026-12-06); `reviewer-app:local` (092fd787…, md5 `runner.py`/`worker.py`/`worker_entry.py` сверены с деревом) и `reviewer-b:2.4.2` (d9d2e7a5…) соответствуют актуальным исходникам |
| Verifier | `docs/07-verification/T-10.md` — раунды 1–10: F-1…F-32 закрыты; раунд 10 — `APPROVE` (D-125, §61-§65); открытых findings нет |

## 8. Changelog плана

| Дата | Что изменилось | Причина |
|---|---|---|
| 2026-12-02 | Создан план W1 `w1-vertical-slice`; задачи T-1…T-11; T-10 blocked; T-11 в W1 | Декомпозиция утверждена; QD-1/QD-2 resolved; старт реализации |
| 2026-12-02 | T-1 verified (APPROVE); T-2 started | Verifier APPROVE; evidence T-1 приложен; текущий фокус T-2 |
| 2026-12-02 | T-2 verified (APPROVE, Q-T2-1 LIMIT); T-3 started | Verifier APPROVE; F-1…F-4 исправлены; текущий фокус T-3 |
| 2026-12-02 | T-3 verified (APPROVE); T-4 started | Verifier APPROVE; F-1…F-4 закрыты; D-T3-1…D-T3-3 зафиксированы; текущий фокус T-4 |
| 2026-12-02 | T-4 verifier round 2: NEEDS_WORK, residual F-1 cleanup race; fix in progress | Verifier report `docs/07-verification/T-4.md`; T-4 остаётся in_progress |
| 2026-12-02 | T-4 verified (APPROVE, F-1…F-8 closed); T-5 started | Verifier APPROVE; residual F-1 cleanup race fixed; текущий фокус T-5 |
| 2026-12-02 | T-5 verified (APPROVE, F-1…F-4 closed); T-6 started | Verifier APPROVE; текущий фокус T-6 |
| 2026-12-02 | T-6 verified (APPROVE, F-1…F-4 closed); T-7 started | Verifier APPROVE; текущий фокус T-7 |
| 2026-12-02 | T-7 verified (APPROVE, F-1/F-2 closed, Q-T7-1 D-097); T-8 started | Verifier APPROVE; текущий фокус T-8 |
| 2026-12-02 | T-8 verified (APPROVE, F-1…F-8 closed); T-9 started | Verifier APPROVE; текущий фокус T-9 |
| 2026-12-02 | T-9 verified (APPROVE, F-1…F-5 closed); T-11 started | Verifier APPROVE; текущий фокус T-11 |
| 2026-12-02 | D-107 accepted: polling pagination/cap + superseded-current-SHA recovery; spec §4.2 и plan §6 обновлены | Verifier F-6/F-7; T-11 |
| 2026-12-02 | T-11 verified (APPROVE, F-1/F-6 closed; 869 тестов с PostgreSQL; NIT-1…NIT-3 не блокируют); D-107 отражён в spec §4.2; T-10 остаётся blocked на live prerequisites | Verifier report `docs/07-verification/T-11.md`; T-10 ждёт PR + P-1/P-3/P-4/P-7 |
| 2026-12-02 | D-109: canonical builds `reviewer-app:local`/`reviewer-b:2.4.2` из pinned digest + probes (uid/Python/git/opencode, socket GID 0); `reviewer/containers/.env` подготовлен локально, остались `GITHUB_PAT`/`ALFAGEN_API_KEY` | D-109 accepted; T-10 prerequisites |
| 2026-12-02 | D-110: создан PR #1 `live-review-probe` → `main` (head `cb691de`, non-draft same-repo, fixture `live_review_probe/`, не для merge); T-10 остаётся blocked только на `GITHUB_PAT`/`ALFAGEN_API_KEY`, live-прогон приостановлен | Явное разрешение пользователя; T-10 prerequisites |
| 2026-12-03 | D-114: live-прогон T-10 успешен — polling → queue → worker → B → validation → publication; reviews `6160324349` (commit `310de66`, 4 inline) и `6160504444` (`5b5dd90`, 5 inline); ревью нашло заложенный дефект `chunk_findings`. T-10 переведён из `blocked` в активную работу, блокеры B-2/B-3 закрыты по факту | Live-прогон оркестратора; GitHub API + DB rows |
| 2026-12-03 | D-111/D-113: внутренний CA Alfa-Bank — `B_CA_CERT_HOST_PATH` (bind source демона) + `B_CA_CERT_CONTAINER_PATH` (worker-visible) + override `containers/compose.ca.yaml`, 4-й read-only mount и `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE`; container без host — fail closed; PEM вне репозитория. §6 дополнен D-W1-5 | Live TLS-ошибка `SSL_connect certificate verify failed` при B → Alfagen |
| 2026-12-03 | D-115: `safe.directory` ровно для пути текущего run-репозитория через `GIT_CONFIG_*`; `*`/`RUN_ROOT` запрещены, `.git/config` не пишется. §6 дополнен D-W1-6 | Live `dubious ownership` rc=128 после `lock_down` на Docker Desktop bind mount |
| 2026-12-03 | D-116: entrypoints `app.worker_entry`/`app.poller_entry` + сравнения enum по значению; `python -m app.worker`/`app.poller` падают fail-loud. §6 дополнен D-W1-7 | Live: дублированный модуль (`__main__` + `app.worker`) ломал `is`-сравнения, `review_id`/`published_at` терялись, `error_code='published'` |
| 2026-12-03 | D-117/D-118: пересобран `reviewer-b:2.4.2` (актуальные guard/re-export скрипты); CA create-ошибка → CONFIG без retry, CA-пути в redaction, нейтральный preflight-текст; spec §9.2/§14 дополнены CA-переменными. §6 дополнен D-W1-8 | Предыдущий вердикт verifier-а (`docs/07-verification/T-10-ca-bundle.md`, F-1…F-5) |
| 2026-12-03 | D-119: live подтверждён после D-115/D-116 — run `300c6c1e` → review `6160814110` (`d7392e6`, 7 inline); `runs.review_id/review_url/published_at` заполнены, `error_code` пуст, `review_complete=t`; `jobs done=3`, `pr_locks=0`, run-каталоги удалены. T-10 переведён в `in_progress` с full evidence | Live run + DB row + GitHub API |
| 2026-12-03 | D-120: verifier T-10 — `NEEDS_WORK`. Функционально T-10 закрыт; F-1 MAJOR (этот план устарел), F-2/F-3 MINOR (CA-атрибуция, тест entrypoint-а), F-4/F-5 NIT (spec §7.2 и шапка). Начат fix round; §4/§5/§9/§11 переписаны под факт | Verifier report `docs/07-verification/T-10.md` |
| 2026-12-03 | D-112: правило секретов — implementer/verifier не читают `.env`/secret store и не запускают live-вызовы с реальными ключами; live smoke делает только оркестратор | Явный запрет пользователя; инцидент чтения `.env` сабагентом |
| 2026-12-03 | **F-1 закрыт:** §3 (T-10 → `in_progress (fixes: F-2/F-3)` с evidence T-10.md/T-10 verification), §4 (fix round + следующий шаг), §5 (B-1…B-5 `resolved`, добавлен B-8 про закрытие PR #1), §7 (детальная таблица T-10: PR/review URLs, run id, DB row, cursor, cleanup), §9 (P-1/P-3/P-4/P-5/P-6/P-7), §11 (exit criteria отмечены), §12 (точка продолжения) | Verifier F-1 MAJOR; AGENTS.md §3/§6.2 — гейт «план актуален» |
| 2026-12-03 | **Fix round 2:** F-2 (CA-атрибуция строго по CA host path в тексте ошибки демона; generic mount-фразы больше не дают CONFIG; repo/input/config-отказ остаётся transient), F-3 (entrypoint-тест: невалидный env + spy на `load_settings`), F-4 (§7.2 TLS-env), F-5 (шапка spec + D-065 `accepted` в Приложении Б), F-8 (spec §9.2 про строгую атрибуцию), F-9 (`proposed` в Приложении Г → accepted), F-10 (T-10.md §2.1: значения курсора из разных циклов). `reviewer-app:local` пересобран (092fd787…), md5 ключевых модулей сверены с деревом; 921 тест | Verifier T-10 раунд 2 (`docs/07-verification/T-10.md` §10-§17) |
| 2026-12-03 | **Fix round 3 (F-11/F-12/F-13/F-14):** план выровнен (`:82`, `:147`, `:187`, `:267`, `:270-272`, `:309-310`); `T-10.md` §2.1 переписан по логам (два цикла: `23:19:26` → `cursor=23:18:30`; `23:21:32` → `deduplicated=1`, `cursor=23:20:48`); `last_polled_at` помечен как растущий; диапазоны строк `T-10-ca-fix2.md` (`526-534`, `147-206`); `D-058` в `scope.md` → `accepted`, `proposed` больше нет | Verifier T-10 раунд 3 (`docs/07-verification/T-10.md`) |
| 2026-12-03 | **Fix round 4 (F-16…F-19):** §12 синхронизирован со state (`next: T-10_verify_final`, Q-50, F-16…F-19); диапазон decision log → D-122; §13 снят с Q-49; добавлена запись changelog для раунда 4 | Verifier T-10 раунд 5 (`docs/07-verification/T-10.md` §34-§39) |
| 2026-12-03 | **Fix round 5 (F-20…F-23):** §7 Verifier-строка и §11 exit criteria больше не называют F-11/F-15 открытыми; нумерация раундов выровнена; шапка отчёта проверки → раунд 6; вердикт раунда 5 зафиксирован как D-123 | Verifier T-10 раунд 6 (`docs/07-verification/T-10.md` §40-§45) |
| 2026-12-03 | **Fix round 6 (F-24…F-27):** следующий раунд и диапазон decision log → D-123 (§2/§12/§11); changelog дополнен записью round 6 в хронологическом порядке; §3/§4/§7/§11/§12 переведены на актуальный на тот момент диапазон закрытых findings; сводка раундов в отчёте проверки дополнена | Verifier T-10 раунд 7 (`docs/07-verification/T-10.md` §46-§51) |
| 2026-12-03 | **Fix round 7 (F-26/F-28…F-32):** изменение метода — вместо точечных правок переписаны §4 и §12 целиком; единый диапазон `F-1…F-32`; changelog дополнен round 6 и round 7; атрибуция F-26/F-28 в раунде 7 | Verifier T-10 раунд 9 (`docs/07-verification/T-10.md` §56-§60) |
| 2026-12-03 | **T-10 `APPROVE` (D-125), раунд 10:** §1 (fix round снят, T-10 принят), §2 (диапазон decision log → D-125), §3 (T-10 → `verified` с evidence `T-10.md`/файлом проверки), §4 (фокус — W1 exit; остались только ротация PAT и закрытие PR #1), §5 (B-8 и ротация PAT как единственные остатки), §7 (T-10 evidence/verifier → раунды 1–10, APPROVE), §11/§12/§13 (снят финальный verifier, T-1…T-11 все verified). F-1…F-32 закрыты; расхождений нет | Verifier report `docs/07-verification/T-10.md` §61-§65; D-125 |
| 2026-12-06 | **W1 закрыт (`done`).** Контрольный прогон (D-127): head `13902aa` → job `7d1b242e` → run `0df9dbdf` → review `6211442827` (`COMMENTED`, 6 inline); `review_id`/`published_at` персистятся, `jobs done=4`, `pr_locks=0`, run-каталоги пусты; 921 тест с PostgreSQL, `ruff`/`format`/`mypy`/lock зелёные. D-126: ротация `GITHUB_PAT` отложена пользователем → технический долг B-9; §11 помечает пункт как `[~]` deferred, PR #1 оставлен стендом (fixture не удаляется). Обновлены §1 (статус W1, D-127), §2 (D-001…D-127), §3 (T-10 evidence + control run), §4 (фокус — W1 закрыт, следующий шаг W2), §5 (B-8 `deferred`, новый B-9), §7 (контрольный run), §11/§12/§13 (W1 `done`) | Отчёт `docs/06-implementation/T-10-control-run.md`; D-126, D-127; функциональные критерии W1 выполнены |

## 9. Prerequisites

| ID | Prerequisite | Статус | Влияние |
|---|---|---|---|
| P-1 | PAT Романа с доступом к `yandex-takehome` и review/comment | **resolved**: ключ получен; live опубликованы reviews `6160324349`/`6160504444`/`6160814110`/`6211442827` (comment + inline работают); ротация ключа отложена — технический долг B-9 (D-122/D-126), §11 | T-3/T-8/T-10 |
| P-2 | webhook + secret/tunnel | optional | T-3 код; live-check не зависит |
| P-3 | `alfagen`, модель `VIP-EVC-DeepSeek-V4.1-Flash`, ключ | **resolved**: ключ получен, модель отвечает, TLS к `alfagen.moscow.alfaintra.net` проходит с CA bundle (D-111/D-113); три прогона дали валидный JSON | T-5/T-6/T-10 |
| P-4 | Docker/Compose host и Docker socket для C app | resolved (D-109): canonical builds + socket probe, `DOCKER_GID=0`; образ `reviewer-b:2.4.2` пересобран (D-117) | T-2/T-5/T-10 |
| P-5 | Реальный non-draft same-repo PR | resolved (D-110): PR #1 `live-review-probe` → `main`; live-прогон выполнен четырежды (D-114/D-119/D-127); PR оставлен стендом (D-126) | T-10 live; W1 exit |
| P-6 | Сеть C→GitHub, B→Alfagen | **verified live**: polling/GET PR → 200, публикация review → 200, B → Alfagen → JSON | T-3/T-5/T-6 |
| P-7 | Секреты в `.env`/secret store, не в репозитории | resolved: `reviewer/containers/.env` (0600, gitignored) содержит `GITHUB_PAT`/`ALFAGEN_API_KEY`; verifier T-10 §3.7 подтвердил отсутствие секретов в репозитории/логах/образе B | все |

**T-10 external PR (отдельно):** Q-18 закрыт; PR #1 создан с разрешения
пользователя (D-110) и использован для live-прогонов:
https://github.com/BorisSmorodin/yandex-takehome/pull/1, ветка
`live-review-probe`, head прошёл `d7392e6` → `13902aa`, non-draft same-repo,
open; fixture `live_review_probe/` временный, PR не для merge. Приёмка T-10
выполнена (D-125, раунд 10), контрольный прогон — D-127. По D-126 **PR #1
оставлен открытым как стенд** для последующих прогонов: не закрывается,
fixture не удаляется, в `main` не мержится (B-8 → `deferred`).

## 10. Docker socket risk (D-079)

C app получает доступ к Docker socket, чтобы запускать ephemeral B-контейнеры.
Это высокие привилегии: компрометация C app фактически даёт доступ к Docker
host. Риск принят для прототипа (D-079).

Митигации:

- B-контейнер не получает Docker socket, PAT, DB URL и webhook secret;
- B — non-root, read-only rootfs, ограниченный egress только к Alfagen;
- C app — доверенная граница; PAT только у C; B не имеет GitHub-доступа;
- run-root монтируется в C app и Docker daemon по одному пути; B видит только
  подкаталоги конкретного run;
- T-5/T-18 проверяют отсутствие socket/host FS у B и egress allowlist.

Остаточный риск: compromise C app = compromise Docker host. Это принято для
прототипа и должно быть отмечено в runbook/README.

## 11. Exit criteria W1

- [x] T-1…T-11 выполнены и проверены (`verified`, APPROVE; T-10 — D-125).
- [x] Dry-run artifact существует; GitHub не вызывается в dry-run (T-9, `docs/07-verification/T-9.md`).
- [x] T-10 live-прогон по PR #1 выполнен (D-114/D-119): polling → queue → worker → B → validation → publication.
- [x] Реальный PR получает ровно один `COMMENT` review на head SHA через polling (reviews `6160324349`@`310de66`, `6160504444`@`5b5dd90`, `6160814110`@`d7392e6`, `6211442827`@`13902aa`).
- [x] Review содержит summary; inline — 4/5/7/6 findings с валидной позицией.
- [x] PAT отсутствует в B; B не имеет socket/host FS (структурно + тесты, Q-T10-2).
- [x] Checkout чистый; cleanup выполнен (`jobs done=3` приёмка / `done=4` контрольный прогон, `pr_locks=0`, run-каталоги удалены); логи/DB row/polling cursor сохранены.
- [x] `runs.review_id`/`review_url`/`published_at` персистятся после D-116 (run `300c6c1e`, повторно — run `0df9dbdf`, D-127).
- [x] Контрольный прогон на свежем head `13902aa` подтвердил воспроизводимость конвейера (D-127, `docs/06-implementation/T-10-control-run.md`): 921 тест с PostgreSQL, `ruff`/`format`/`mypy`/lock зелёные.
- [x] Evidence T-1…T-11 приложен; W2/deferred не начаты.
- [x] Финальный verifier T-10 — `APPROVE` (D-125, раунд 10; findings F-1…F-32
      закрыты, новых нет).
- [~] `GITHUB_PAT` ротирован и `reviewer/containers/.env` перезаполнен (D-122) —
      **deferred, технический долг D-126 (B-9)**: пользователь отложил ротацию
      до окончания разработки (токен задействован в MCP и других системах).
      Контракт D-122 (запрет печатать/грепать/интерполировать секреты) остаётся
      в силе. Не блокирует закрытие W1.
- [x] Временный PR #1 **оставлен открытым как стенд** (D-126, B-8 → `deferred`):
      fixture `live_review_probe/` не удаляется, в `main` не мержится (D-110,
      Q-T10-5).

W1 **закрыт 2026-12-06** по функциональным критериям: все пункты выполнены,
кроме отложенной ротации `GITHUB_PAT`, которая переведена в технический долг
B-9 (D-126). T-1…T-11 `verified` (T-10 — `APPROVE`, D-125, подтверждён
контрольным прогоном D-127), live-evidence подтверждён, открытых findings и
документальных блокеров нет.

## 12. Как продолжить с чистого листа

Новая сессия должна прочитать:

1. `AGENTS.md`;
2. `docs/00-process/state.yaml`;
3. `docs/00-process/decision-log.md` (D-063…D-127);
4. `docs/05-decomposition/decomposition.md`;
5. этот план;
6. последние отчёты реализации/проверки: `docs/06-implementation/T-1.md`,
   `docs/07-verification/T-1.md`, `docs/06-implementation/T-2.md`,
   `docs/07-verification/T-2.md`, `docs/06-implementation/T-3.md`,
   `docs/07-verification/T-3.md`, `docs/06-implementation/T-4.md`,
   `docs/07-verification/T-4.md`, `docs/06-implementation/T-5.md`,
   `docs/07-verification/T-5.md`, `docs/06-implementation/T-6.md`,
   `docs/07-verification/T-6.md`, `docs/06-implementation/T-7.md`,
   `docs/07-verification/T-7.md`, `docs/06-implementation/T-8.md`,
   `docs/07-verification/T-8.md`, `docs/06-implementation/T-9.md`,
   `docs/07-verification/T-9.md`, `docs/06-implementation/T-11.md`,
   `docs/07-verification/T-11.md`, `docs/06-implementation/T-10.md`,
   `docs/06-implementation/T-10-control-run.md`, `docs/07-verification/T-10.md`.

**Текущая точка:** W1 **`done`** (закрыт 2026-12-06). T-10 `verified`
(`APPROVE`, D-125, раунд 10) и подтверждён контрольным прогоном (D-127).
Следующий шаг — **W2 (T-12…T-18)**, старт только по отдельному решению
пользователя; нового живого плана W2 ещё нет.

**Что уже сделано:** spec и decomposition утверждены; план W1 создан;
T-1…T-11 все `verified` (APPROVE). T-10 выполнен live и принят 2026-12-03
(D-125): PR #1 (`live-review-probe` → `main`) получен через polling, прошёл
queue → worker → B → validation → publication; run `300c6c1e` опубликовал
review `6160814110` на `d7392e6` (D-114, D-119). 2026-12-06 выполнен
контрольный прогон (D-127): head `13902aa` → job `7d1b242e` → run `0df9dbdf`
→ review `6211442827` (`COMMENTED`, 6 inline), `review_id`/`published_at`
персистятся, `jobs done=4`, `pr_locks=0`, run-каталоги пусты
(`docs/06-implementation/T-10-control-run.md`). Попутно закрыты live-дефекты:
внутренний CA Alfa-Bank (D-111/D-113), `safe.directory` (D-115),
entrypoints/enum-сравнения (D-116), пересборка B-образа (D-117),
CA create-failure (D-118). W1 переведён в `done` по функциональным критериям.

**Что идёт сейчас:** ничего — W1 закрыт, новых задач в работе нет. Verifier
T-10 прошёл раунды 1–10 (вердикты D-120, D-121, D-123…D-125); раунд 10 —
`APPROVE`, все F-1…F-32 закрыты, открытых findings нет. Реализации и проверок
по W1 не требуется.

**Что не начато (W2):** T-12…T-18 не начаты — нет живого плана W2, задачи в
`scheduled`/`todo` статусах декомпозиции; approve/request-changes, replies,
per-repo config, linters sandbox, UI, audit, eval (T-19, T-20…T-24) не
затрагивались. Старт W2 требует отдельного решения пользователя и нового
плана `docs/06-implementation/plans/<w2-plan-id>.md`.

**Что делать дальше:**
1. при старте W2 — получить решение пользователя и создать живой план W2 из
   `docs/00-process/templates/plan.md`;
2. ротация `GITHUB_PAT` (B-9, D-122/D-126) — технический долг, выполняется
   пользователем вне рамок W1 перед выходом из разработки; PR #1 остаётся
   открытым стендом (D-126).

**Что нельзя трогать:** `.opencode/` (dev harness), чужие артефакты фаз,
`state.yaml`/`decision-log.md` (обновляет оркестратор), код вне `reviewer/`,
W2/deferred до решения пользователя. Не включать automation note, не добавлять
approve/replies/per-repo/linters в W1. Не мержить и не закрывать PR #1.
Не читать/печатать `.env` (D-112, D-122).

**Где evidence:** `docs/06-implementation/T-1.md`…`T-11.md`,
`docs/07-verification/T-1.md`…`T-11.md` (полный список выше),
`docs/06-implementation/T-10-control-run.md` (контрольный прогон D-127), этот
план §7 (таблица T-10: PR/review URLs, run id, DB row, cursor, cleanup).

## 13. Критерии завершения волны/эпика

**Статус волны: `done` (закрыт 2026-12-06).**

- [x] W1 exit criteria §11 выполнены; единственный отложенный пункт — ротация
      `GITHUB_PAT` (B-9, технический долг D-126) — не блокирует закрытие.
- [x] T-10 evidence содержит PR/review URLs, polling cursor, логи, DB row и
      контрольный прогон (§7, `docs/06-implementation/T-10-control-run.md`).
- [x] Все задачи T-1…T-11 в статусе `done` или `verified`; T-10 — `verified`
      (APPROVE, D-125; подтверждён D-127).
- [x] План обновлён под D-111…D-127; blocker Q-18 закрыт (PR #1 создан и
      использован); Q-50 закрыт (T-10 APPROVE); Q-51 (W1 exit) закрыт этим
      обновлением.
- [x] Следующая волна W2 не начата: T-12…T-18 в работе не были, живого плана
      W2 нет; старт требует отдельного решения пользователя.
- [x] Технический долг зафиксирован явно: B-9 — ротация `GITHUB_PAT`
      (D-122/D-126); B-8 — PR #1 оставлен стендом (D-126).
