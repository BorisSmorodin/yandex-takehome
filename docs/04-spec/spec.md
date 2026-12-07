# Спецификация поведения — v1

Статус: утверждён 2026-12-02 (D-076) — Q-SP-1…Q-SP-12 resolved; Q-SP-5
accepted, не приоритет MVP; гейт `spec` закрыт, проект переведён в `decompose`
Фаза: `spec`
Дата: 2026-12-02
Утверждение: утверждён пользователем 2026-12-02 (D-076); последующие правки —
accepted amendments D-111, D-113, D-144/D-145, D-162/D-163, D-168 (см. ниже)
Версия: v1

Основание: `docs/00-process/brief.md`; `docs/01-concept/concept.md` (v2);
`docs/02-research/research.md` (v1); `docs/02-research/sources.md`;
`docs/03-scope/scope.md` (approved 2026-12-02); решения D-001…D-062 из
`docs/00-process/decision-log.md`.

Связанные решения: D-049…D-062 accepted (D-058 accepted 2026-12-02).
Решения этой спецификации — D-063…D-075 (Приложение Б); все accepted
(включая D-065 — контракт review JSON v1: это контракт данных, а не отдельная
Q-SP-развилка).

Правки после начала `implement`: D-111 и D-113 — операторский CA bundle для B
(`B_CA_CERT_HOST_PATH`, `B_CA_CERT_CONTAINER_PATH`, условный четвёртый mount
`/opt/reviewer/ca/ca.pem` и TLS-env B); затронуты §9.2 и §14, остальное
поведение не меняется. Закрыт долг §14 из T-9: `RUN_ROOT_HOST_PATH`,
`REVIEWER_CONFIG_HOST_PATH` (host-visible bind sources) и worker-visible
`OPENCODE_CONFIG_DIR`; §9.2 уточнён про источники mount'ов.

Правки W2: D-144/D-145 — политика output scan. `suspected_injection` больше не
ужесточает скан и не блокирует публикацию; блокируется только структурно
объективное, семантические маркеры инъекций не блокируют. Затронуты §5.4 и §6.6.

Правки перед live-приёмкой W3: D-162 (egress) и D-163 (провайдер-абстракция).
D-162 отменяет egress-allowlist для B: сеть `provider` изолирована от
control-network, egress наружу не ограничивается; защита — отсутствие у B
сетевых инструментов и единственный исходящий клиент OpenCode, остаточный риск
принят. Затронуты §11.1, §11.2, §11.3, §16.5, AC-19.
D-163 убирает привязку к одному провайдеру: `PROVIDER_NAME`, `PROVIDER_BASE_URL`,
`PROVIDER_API_KEY`, `PROVIDER_MODEL` (OpenAI-compatible), `OPENCODE_MODEL`
вычисляется как `{PROVIDER_NAME}/{PROVIDER_MODEL}`. Переменные `ALFAGEN_*` не
поддерживаются: алиасов нет, при их наличии B не запускается (`fail closed`).
Затронуты §1.1, §7.2, §7.3, §7.6, §8.4, §12.1, §12.2, §13, §14, §16.1, §16.5,
§16.6, AC-19.

Правки W3 (spec-hardening): D-168 — pre-B diff cap. Если diff превысил
предварительный cap уже при получении из GitHub, B не запускается и пояснения от
B не существует; в этом случае нейтральный `summary` детерминированно формирует
C. §6.5 и §8.5 получают явное исключение к правилу «пояснение пишет B», AC-12
описывает два пути с одним контрактом. Затронуты §2.2, §2.4, §3, §4.4, §5.3,
§6.4, §6.5, §8.4, §8.5, §13, §16.1, §16.4, §16.5, AC-12.

## Как читать документ

- `должен` — обязательное требование; `следует` — рекомендация, отступление
  требует обоснования; `может` — допустимая опция.
- `MVP` — объём, зафиксированный в scope и D-049…D-062. `Deferred` — целевой
  продукт, но не MVP; фазировка решается на декомпозиции.
- `accepted` — решение Q-SP подтверждено; открытых Q-SP нет.
- JSON-примеры в документе — контракты данных, а не реализация. Кода в
  спецификации нет.
- Все требования проверяемы через acceptance criteria (§15) и тестовый план
  (§16). Если требование нельзя проверить, оно не считается требованием.

## 0. Границы спецификации

Спецификация описывает поведение MVP:

`same-repo PR в allowlist → webhook + polling reconciliation → durable queue →
изолированный read-only B → JSON → C валидирует и публикует review с COMMENT`.

Она определяет:

- акторов, триггеры, фильтры и состояния прогона;
- контракты webhook, B→C JSON, runner-контракт OpenCode, публикации и состояния;
- правила дедупликации, debounce, retries, timeout, supersede, fail closed;
- безопасность, изоляцию, observability, восстановление и конфигурацию;
- acceptance criteria и тестовый план.

Она не определяет:

- код и структуру классов;
- декомпозицию на задачи;
- approve/request changes и replies как MVP-функциональность;
- UI, пользовательский аудит, eval качества;
- Q-SP-9 (`reviewer/`) подтверждён; это top-level каталог текущего репозитория.

## 1. Акторы и триггеры

### 1.1. Акторы

| Актор | Роль | Права / ограничения |
|---|---|---|
| GitHub.com | Источник событий и API review | Webhook `pull_request`; REST API; Review API; rate limits |
| Роман / PAT | Идентичность всех действий в GitHub | PAT хранится только у C; действия выглядят как действия Романа; self-approve невозможен |
| C | Доверенный control plane: webhook, polling, фильтры, очередь, checkout manager, запуск B, валидация и публикация | Единственный компонент с PAT; доверенная граница; содержит `api`, `worker` и `publisher` как логические части |
| Очередь/state (D) | Durable jobs/runs, dedup, lease, cursors | PostgreSQL 16 — reference; SQLite WAL — fallback для dry-run |
| Worker | Доверенный исполнитель внутри C: claim job, запуск B, JSONL-парсинг, вызов validator/publisher | Не передаёт PAT и GitHub-токен в B; не имеет собственного GitHub-доступа |
| B (`review-orchestrator`) | Продуктовый OpenCode-агент | Read-only; без GitHub-токена; только статический анализ; без shell/edit/сети, кроме сконфигурированного provider endpoint |
| Сабагенты B | `review-context`, `review-security`, `review-style`; `review-performance` опционален | Read-only; только чтение checkout/input; не пишут итоговый JSON |
| C publisher | Валидация и публикация review | Часть C; использует PAT; не вызывает LLM; не переписывает стиль |
| Оператор | Запуск, конфигурация, health, логи, kill switch | Не имеет UI; работает через конфиг и логи |

C — единая доверенная граница. Внутри C допустимы отдельные процессы `api` и
`worker`; B всегда отдельный контейнер и не входит в доверенную границу.

### 1.2. Триггеры MVP

| Триггер | Условие | Действие |
|---|---|---|
| `pull_request.opened` | same-repo PR в allowlist, не draft, state open | Проверить, поставить в очередь, запустить review |
| `pull_request.reopened` | same-repo PR в allowlist, state open | То же |
| `pull_request.ready_for_review` | draft снят | То же |
| `pull_request.synchronize` | новый head SHA | Debounce 30–60 с, затем новый прогон; старый SHA supersede |
| Polling reconciliation | PR обновлён, webhook мог быть потерян | Поставить в очередь отсутствующие прогоны |
| Dry-run | fixture/локальный вход, `DRY_RUN=true` | Выполнить B и валидацию без записи в GitHub |

Не являются триггерами MVP: `closed`, `converted_to_draft`, `edited`,
`pull_request_review`, `pull_request_review_comment`, `issue_comment`,
`pull_request_review_thread`, команды в комментариях, approve/request changes,
ручной re-run через UI.

### 1.3. Фильтры и PR-политика

| Условие | Поведение |
|---|---|
| Репозиторий не в allowlist | Игнорировать; webhook 204; polling пропускает |
| `head.repo.full_name != base.repo.full_name` или разные `repo.id` | Игнорировать; форк не checkout-ится |
| `head.repo` отсутствует | Игнорировать |
| Действие не входит в `opened/reopened/ready_for_review/synchronize` | Игнорировать; 204 |
| `draft=true` и действие не `ready_for_review` | Игнорировать; 204 |
| `state != open`, `merged=true` | Игнорировать |
| Автор PR — бот (`user.type=Bot` или login `[bot]`) | Игнорировать |
| Автор PR — владелец PAT (Роман) | Разрешить для COMMENT-ревью; self-approve не используется |
| Есть human review или human `REQUEST_CHANGES` | Разрешить; публиковать только COMMENT; не dismiss-ить, не approve |
| PR назначен другому | Разрешить; назначение не фильтр (D-028) |
| Ветка/base | Любая; отдельного фильтра нет |
| PR закрыт/смержен/стал draft до публикации | Не публиковать; `skipped` или `superseded` по причине |
| Репозиторий убран из allowlist до публикации | Не публиковать; `skipped` |
| Токен отозван | Не публиковать; `failed` с `auth_failed` |

Человеческие review не удаляются и не dismiss-ятся. Агент не спорит с human
`REQUEST_CHANGES`: его единственное событие в MVP — `COMMENT`.

## 2. Жизненный цикл одного прогона

### 2.1. Состояния

| Состояние | Смысл | Терминальное |
|---|---|---|
| `queued` | Job создан и ждёт `available_at` (debounce/backoff) | нет |
| `claimed` | Worker взял job и lease; прогон ещё не начал checkout | нет |
| `preparing` | C готовит per-run checkout и input-файлы | нет |
| `running` | B-контейнер выполняет `opencode run` | нет |
| `validating` | C проверяет JSON, схему, позиции, head SHA | нет |
| `repairing` | Запускается одна repair-попытка B после невалидного JSON | нет |
| `publishing` | C проверяет состояние PR и публикует review | нет |
| `published` | Review создан или уже существовал; успех | да |
| `skipped` | Политика: draft/closed/bot/allowlist removed/daily cap | да |
| `failed` | Ошибка после исчерпания retries/repair, timeout, security block | да |
| `superseded` | Появился новый head SHA; старый прогон не публикуется | да |

`failed` с `dead_letter=true` — DLQ: автоматического повторного запуска нет.
Новый коммит создаёт новый job с новым `dedup_key`.

### 2.2. Переходы

| Из | В | Триггер | Действие |
|---|---|---|---|
| `queued` | `claimed` | Worker claim, `available_at <= now` | Lease 15 минут, per-PR lock |
| `claimed` | `preparing` | Lock получен, head SHA актуален | Создать run, checkout, input |
| `preparing` | `running` | Checkout/input готовы | Запустить B-контейнер |
| `preparing` | `publishing` | Diff превысил pre-B cap (§2.4) | B не запускается; C формирует нейтральный summary и публикует partial review (§8.5) |
| `running` | `validating` | B exit 0, JSON-блок извлечён | Передать JSON в C validator |
| `validating` | `publishing` | JSON/позиции/head SHA валидны | Проверить PR/allowlist, публиковать |
| `validating` | `repairing` | JSON/схема невалидны, `repair_attempts < 1` | Repair-вызов B с ошибками |
| `repairing` | `running` | Repair-вызов начат | Повторный B с тем же checkout |
| `validating` | `failed` | Невалидно после repair | Fail closed, review не публикуется |
| `publishing` | `published` | Review создан или найден существующий | Сохранить `review.id`, завершить |
| `publishing` | `publishing` | Transient GitHub/network error | Check-then-create, backoff, до 2 retries |
| `publishing` | `failed` | Retries исчерпаны, 401/403, security block | Review не публикуется |
| Любое активное | `superseded` | Новый head SHA/force-push | Публикация старого SHA запрещена |
| Любое до публикации | `skipped` | PR closed/draft/allowlist removed/daily cap | Записать причину, review не публикуется |
| Любое активное | `failed` | Timeout, auth, container crash после retries, malformed after repair | Fail closed, cleanup |

`published`, `skipped`, `failed`, `superseded` — терминальные. Переход из
терминального состояния в активное в MVP не выполняется.

### 2.3. Ключи и дедупликация

- `job.dedup_key = lower(repo_full_name) + "#" + pr_number + "#" + head_sha + "#" + purpose`.
- `purpose` в MVP — `review`.
- `webhook_deliveries.delivery_id` — отдельный уникальный ключ для replay.
- Один `head_sha` — один review; один job — один run.
- Повторная доставка, polling и retry не создают новый review на тот же SHA.
- Новый `head_sha` создаёт новый job; старый queued/active run помечается
  `superseded`.

### 2.4. Тайминги и лимиты

| Параметр | Значение MVP | Примечание |
|---|---|---|
| Webhook HTTP ACK | <10 секунд | Требование GitHub; только ACK + enqueue, не timeout прогона |
| Общий timeout review-прогона | 3600 секунд от `claimed` | Жёсткий предел; после — kill B и `failed` |
| Timeout B | 3300 секунд | Внутри общего timeout |
| Timeout checkout | 120 секунд | Git fetch/checkout |
| Timeout публикации | 60 секунд на запрос | Retries — в общем бюджете |
| Lease job | 900 секунд | Heartbeat продлевает; при потере job восстанавливается через lease |
| Heartbeat | 30 секунд | Продление lease |
| Debounce `synchronize` | 45 секунд (диапазон 30–60) | Настраивается |
| Прогонов на PR в сутки | 5 (диапазон 3–5) | Скользящие 24 часа; лишние — `skipped` |
| Transient retries | 2 (итого до 3 попыток) | Backoff 30 с, затем 120 с, jitter ±10% |
| Repair | 1 | Только для JSON/схемы, не для timeout |
| Findings | 40 (safety cap) | См. §6 |
| Inline findings | 25 (safety cap) | См. §6 |
| Diff (pre-B cap) | 20 MB (20971520 байт) | Фиксированная константа, не env-настройка (в §14 её нет); проверяется при получении diff до запуска B; больше — B не запускается, C публикует нейтральный partial review (§6.5, §8.5) |
| Polling | 60 секунд, jitter 0–10 с | См. §4.2 |
| Polling bootstrap | 15 минут | Первый запуск без исторического backfill |
| Polling PR за цикл | 100 на репозиторий | Сортировка по `updated` desc |

Все значения, помеченные как диапазон, имеют default; изменение default не
требует новой версии spec, если остаётся в диапазоне. Выход за диапазон —
изменение поведения и требует обновления spec.

## 3. Функциональные требования

| ID | Требование | Проверка |
|---|---|---|
| FR-1 | C принимает webhook `pull_request` с валидной HMAC-подписью и отвечает 2xx быстрее 10 секунд | AC-1, AC-2; contract-тест |
| FR-2 | C применяет allowlist, same-repo, action, draft, bot, closed/merged и human review фильтры | AC-3, AC-4, AC-21; unit |
| FR-3 | C дедуплицирует `X-GitHub-Delivery` и `repo+PR+head SHA+purpose` | AC-5, AC-6, AC-23; integration |
| FR-4 | C выполняет debounce `synchronize`, supersede старого SHA и дневной лимит прогонов | AC-7, AC-20; integration |
| FR-5 | C выполняет polling reconciliation с ETag/conditional requests | AC-9; integration |
| FR-6 | Очередь и состояние durable; worker lease, heartbeat, восстановление после рестарта | AC-8; integration |
| FR-7 | C готовит per-run checkout на head SHA; B видит его read-only; checkout очищается | AC-18; e2e |
| FR-8 | B запускается с отдельным config dir, `--standalone`, отключённым project config и без PAT | AC-18, AC-19; security |
| FR-9 | B выполняет только статический read-only анализ; не исполняет код PR, линтеры и тесты | AC-19; security |
| FR-10 | B возвращает JSON review-контракта с финальными `summary` и `message` findings | AC-1, AC-13; contract |
| FR-11 | C валидирует схему, обязательные поля, head SHA, PR, позиции и лимиты | AC-10, AC-11; unit |
| FR-12 | C публикует ровно один review с `COMMENT` на head SHA; check-then-create | AC-10, AC-23; integration |
| FR-13 | C обрабатывает 422, невалидные позиции, пустые findings и partial review, включая pre-B cap (diff превысил лимит → B не запускается, summary формирует C) | AC-11, AC-12, AC-13; integration |
| FR-14 | C повторно проверяет allowlist, PR state и head SHA перед публикацией | AC-7, AC-24; integration |
| FR-15 | C блокирует/редактирует секреты и PII, не переписывая стиль, и не добавляет automation note | AC-16, AC-17; security |
| FR-16 | C пишет операционные логи/метрики, позволяющие восстановить прогон | AC-25; integration |
| FR-17 | Dry-run выполняет B и валидацию без записи в GitHub | AC-18; e2e |
| FR-18 | Конфигурация, allowlist, provider/model, caps и kill switch применяются без per-repo config | AC-1, AC-20; unit |
| FR-19 | Сбои GitHub/LLM/контейнера/БД переводят прогон в предсказуемое терминальное состояние | AC-8, AC-15, AC-24; negative |
| FR-20 | MVP не выполняет approve/request changes/replies и не публикует automation note | AC-21; contract |
| FR-21 | Язык review соответствует языку репозитория/PR по правилам §6.4 | AC-22; e2e |
| FR-22 | Читаемость review соответствует ручному чек-листу scope O-8 | AC-1, AC-13; manual/e2e |

## 4. Правила поведения

### 4.1. Webhook

- Endpoint: `POST /webhooks/github` (путь настраивается `WEBHOOK_PATH`).
- Обязательные заголовки: `X-GitHub-Event`, `X-GitHub-Delivery`,
  `X-Hub-Signature-256`.
- Подпись: HMAC SHA-256 по сырому телу; сравнение timing-safe; секрет
  `GITHUB_WEBHOOK_SECRET`. Неверная/отсутствующая подпись — 401, job не
  создаётся.
- `X-GitHub-Event` должен быть `pull_request`; иначе 204.
- `action` должен быть `opened`, `reopened`, `ready_for_review` или
  `synchronize`; иначе 204.
- `X-GitHub-Delivery` уникален; повторная доставка — 204, job не создаётся.
- Тело не сохраняется целиком; C извлекает только поля §5.1. Максимальный размер
  тела — 25 MB; больше — 413. Payload не пишется в логи и БД.
- C отвечает 2xx быстрее 10 секунд; тяжёлая работа — только через очередь.
- Коды: `202` — job поставлен в очередь; `204` — проигнорировано/дубль;
  `400` — malformed/missing required; `401` — неверная подпись; `413` — слишком
  большое тело; `503` — очередь/БД недоступны; `500` — непредвиденная ошибка.
- При 503 GitHub не redeliver-ит автоматически; polling reconciliation должен
  добрать событие.
- `PROCESSING_ENABLED=false` — 204 и запись в лог; polling не создаёт jobs.
- C не выполняет синхронный LLM-вызов в обработчике webhook.

### 4.2. Polling reconciliation

- C периодически (default 60 с, jitter 0–10 с) опрашивает каждый allowlist
  репозиторий: `GET /repos/{owner}/{repo}/pulls?state=open&sort=updated&direction=desc&per_page=100`.
- Pagination: до 10 страниц / до 1000 open PR на репозиторий за цикл.
  Страницы 11+ (>1000 open PR) deferred и не считаются полным backfill.
- Cap новых jobs: не более 100 новых jobs на репозиторий за цикл. Остальные
  подходящие PR обрабатываются в следующих циклах; cap не отключает
  superseded-current-SHA recovery.
- Используется `If-None-Match`/ETag; 304 не расходует primary rate limit и не
  создаёт jobs по list. Superseded-current-SHA recovery выполняется даже при 304.
- Первый запуск: `last_seen_updated_at = now - 15 минут`; исторический backfill
  глубже не выполняется.
- Для каждого PR с `updated_at >= cursor` применяются фильтры §1.3; при
  отсутствии job для текущего head SHA создаётся job с `trigger=polling`.
- Superseded-current-SHA recovery не зависит от list/ETag/cursor: C сканирует
  локальные jobs со `status=superseded`, получает PR metadata
  (`GET /repos/{owner}/{repo}/pulls/{number}`) и reopen-only, если:
  `job.head_sha == current PR head SHA`, PR `open`, `draft=false`, `merged=false`,
  same-repo, daily cap не превышен, у PR нет `review_id` и активного run.
  Recovery не двигает cursor/ETag и не создаёт новый job вместо superseded;
  при несоответствии job остаётся `superseded`.
- Курсор обновляется только после успешной обработки страницы; при ошибке
  API/rate limit курсор не двигается, ошибка логируется, следующий цикл
  повторяет.
- Polling не заменяет webhook, а страхует его; оба канала используют один
  `dedup_key`.
- Polling не создаёт jobs для fork/outside allowlist/draft/bot/closed.
- D-107 уточняет D-067/Q-SP-4: историческая формулировка «100 PR/цикл» относится
  к cap 100 новых jobs, а не к сканированию; сканирование — до 10 страниц /
  1000 open PR за цикл.

### 4.3. Очередь, per-PR serialization и lease

- Job создаётся в транзакции; `dedup_key` unique; повторный insert возвращает
  существующий job и не создаёт новый.
- При `synchronize` job получает `available_at = now + DEBOUNCE_SECONDS`; более
  старый queued job того же PR помечается `superseded`.
- `opened`, `reopened`, `ready_for_review` — `available_at = now` (без debounce).
- Worker claim: только `status=queued`, `available_at <= now`; `FOR UPDATE SKIP
  LOCKED`; lease 900 с; heartbeat 30 с.
- Per-PR lock: одновременно активен только один run на PR. Если lock занят,
  job остаётся `queued` с `available_at = now + 30 с`.
- Новый head SHA: старый queued/active run помечается `superseded`; B старого
  run может быть остановлен; публикация старого SHA запрещена.
- Если lease истёк, job возвращается в `queued`, если attempts позволяют; иначе
  `failed` с `dead_letter=true`. Stale B-контейнеры и run-директории убираются
  sweeper-ом.
- `WORKER_CONCURRENCY=1` в reference; при нескольких worker-ах per-PR lock и
  `SKIP LOCKED` обязательны.

### 4.4. Retries, repair и fail closed

- Transient-ошибки: network timeout, GitHub 5xx/429, LLM provider timeout/5xx,
  container start failure. Максимум 2 retry (итого 3 попытки), backoff 30 с,
  затем 120 с, jitter ±10%; `retry-after` GitHub имеет приоритет.
- Repair: только для отсутствующего/невалидного JSON или schema violation;
  максимум 1 repair-вызов B. Repair получает те же checkout/input и список
  validation errors. Repair не выполняется после timeout B.
- После исчерпания retries/repair — `failed`, `dead_letter=true`; review не
  публикуется. Никакого «частично опубликованного» review при ошибке
  валидации/безопасности.
- Timeout B 3300 с: SIGTERM, ожидание 10 с, SIGKILL; run `failed` с `timeout`;
  repair не запускается. Общий timeout прогона — 3600 с.
- Malformed JSON после repair — `failed`; отсутствие JSON — `failed`.
- Ошибка публикации после успешного B: B не перезапускается; C повторяет
  публикацию с check-then-create в пределах transient budget.
- Pre-B cap (diff превысил §2.4): это не transient-ошибка и не отказ валидации —
  retry/repair не выполняются, B не запускается, C публикует детерминированный
  partial review (§6.5, §8.5).
- Fail closed — default. Fail open не допускается.

### 4.5. Идемпотентность публикации и check-then-create

- Официального `Idempotency-Key` у GitHub Review API нет.
- Перед созданием review C:

  1. Если run уже имеет `review_id`, получить review; если он существует и
     `commit_id == head_sha` — считать опубликованным.
  2. Иначе перечислить reviews PR (пагинация, максимум 10 страниц по 100).
     Отфильтровать `commit_id == head_sha` и `user.login == PAT owner`.
     Для проверки возможного дубля учитывать только reviews с
     `submitted_at >= run.started_at - 5 минут`; более ранние human reviews не
     блокируют создание COMMENT.
  3. Если найден ровно один review с телом, равным финальному `summary` после
     redaction, — считать опубликованным.
  4. Если найден review с тем же `commit_id`, но другим телом, или несколько
     подходящих review после старта run — `publication_ambiguous`, fail closed
     без создания нового review.
  5. Иначе — создать review.

- После `201 Created` сохранить `review.id` и `published_at`.
- После timeout/5xx повторить шаги 1–4; слепой POST запрещён.
- Один review на `head_sha`: уникальный индекс в БД и проверка GitHub.
- Если review уже существует, повторная публикация не создаёт второй review;
  run помечается `published` с `existing_review=true`.
- 401/403 auth — `failed`, без retry; 429 — backoff по `retry-after`.
- 422 обрабатывается по §8.3, не retry-ится тем же payload.

### 4.6. Stale SHA, PR state, allowlist и токен

Перед publicацией C повторно проверяет:

- `GET /repos/{owner}/{repo}/pulls/{number}`;
- `head.sha == job.head_sha`; иначе `superseded`;
- `state == open`, `draft == false`, `merged == false`; иначе `skipped`;
- репозиторий всё ещё в allowlist; иначе `skipped`;
- PAT действителен; 401 — `failed` с `auth_failed`.

Если проверка невозможна из-за сети/GitHub 5xx — transient retry; после
исчерпания — `failed`, review не публикуется.

### 4.7. Дневной лимит и kill switch

- Не более 5 прогонов на PR за скользящие 24 часа (диапазон 3–5).
- Считать прогоны, дошедшие до `running` (B запущен); queued/superseded/skipped
  события лимит не расходуют.
- Лишний job создаётся как `skipped` с `reason=daily_run_limit`; B не
  запускается; событие логируется.
- `PROCESSING_ENABLED=false`: webhook 204, polling не создаёт jobs, worker не
  claim-ит новые jobs; уже запущенные прогоны могут завершиться. Это ручной
  kill switch, не автоматический.
- `DRY_RUN=true`: B и валидация выполняются по fixture; GitHub API write и
  публикация запрещены; результат — JSON-артефакт и логи.

## 5. Контракты данных

### 5.1. Webhook subset

C использует только перечисленные поля; остальное игнорируется и не сохраняется.

| Поле | Назначение |
|---|---|
| `action` | `opened`, `reopened`, `ready_for_review`, `synchronize` |
| `number` | Номер PR |
| `repository.full_name` | Allowlist и dedup |
| `repository.id` | Same-repo проверка |
| `pull_request.number` | Номер PR |
| `pull_request.state` | `open`/`closed` |
| `pull_request.draft` | Draft-фильтр |
| `pull_request.merged` | Merged-фильтр |
| `pull_request.user.login` | Bot-фильтр; автор |
| `pull_request.user.type` | `Bot`/`User` |
| `pull_request.title` | Контекст B |
| `pull_request.body` | Контекст B; недоверенный текст |
| `pull_request.html_url` | Логи/контекст |
| `pull_request.head.sha` | Head SHA, dedup |
| `pull_request.head.ref` | Контекст |
| `pull_request.head.repo.full_name` | Same-repo |
| `pull_request.head.repo.id` | Same-repo |
| `pull_request.base.repo.full_name` | Same-repo |
| `pull_request.base.repo.id` | Same-repo |
| `pull_request.base.ref` | Контекст |
| `pull_request.updated_at` | Polling/курсор |
| `pull_request.additions`, `deletions`, `changed_files` | Оценка размера, если есть |

Заголовки: `X-GitHub-Event`, `X-GitHub-Delivery`, `X-Hub-Signature-256`.
Raw payload не пишется в БД/логи.

### 5.2. Review JSON schema v1

B возвращает один JSON-объект, обёрнутый маркерами:

```text
BEGIN_REVIEW_JSON
{ ... }
END_REVIEW_JSON
```

Пример:

```json
{
  "schema_version": "1.0",
  "purpose": "review",
  "repo": "owner/repo",
  "pr_number": 42,
  "head_sha": "0123456789abcdef0123456789abcdef01234567",
  "event": "COMMENT",
  "summary": "Короткий связный обзор изменений и основных рисков.",
  "review_complete": true,
  "incomplete_reason": null,
  "suspected_injection": false,
  "findings": [
    {
      "id": "F-1",
      "severity": "major",
      "path": "src/app.py",
      "line": 42,
      "side": "RIGHT",
      "start_line": null,
      "start_side": null,
      "title": "Не обработан отказ внешнего вызова",
      "message": "Здесь исключение провайдера не перехватывается: при таймауте запрос упадёт с 500. Стоит обработать ошибку и вернуть предсказуемый ответ."
    }
  ]
}
```

| Поле | Тип | Обязательность | Правило |
|---|---|---|---|
| `schema_version` | string | да | `"1.0"` |
| `purpose` | string | да | `"review"` в MVP; `"reply"` — deferred |
| `repo` | string | да | Точно `owner/name`, совпадает с job |
| `pr_number` | integer | да | Совпадает с job |
| `head_sha` | string | да | 40 hex, совпадает с job |
| `event` | string | да | Только `"COMMENT"` в MVP |
| `summary` | string | да | 1–8000 символов; финальный текст review |
| `review_complete` | boolean | да | `false`, если анализ/публикация неполные |
| `incomplete_reason` | string/null | да | `null` при `true`; иначе одно из §5.3 |
| `suspected_injection` | boolean | да | Сигнал B; не публикуется |
| `findings` | array | да | 0–40 элементов |

### 5.3. Finding schema

| Поле | Тип | Обязательность | Правило |
|---|---|---|---|
| `id` | string | да | 1–64 символа; уникален в review |
| `severity` | enum | да | `nit`, `minor`, `major`, `critical` |
| `path` | string | да | Относительный POSIX путь, 1–1024; должен быть в PR files |
| `line` | integer | да | ≥1; должен быть в diff на выбранной стороне |
| `side` | enum | да | `RIGHT` или `LEFT` |
| `start_line` | integer/null | да | Если задан — многострочный комментарий |
| `start_side` | enum/null | да | Обязателен при `start_line`; в MVP равен `side` |
| `title` | string | да | 1–200 символов; внутренний ярлык, не публикуется |
| `message` | string | да | 1–4000 символов; финальный текст inline-комментария |

`message` — каноническое поле. `body` не принимается. `title` не публикуется:
он нужен для сортировки, логов и дедупликации.

`incomplete_reason` enum:

- `diff_too_large` — diff/контекст превысил возможности анализа (в том числе
  pre-B cap: B не запускался, §6.5);
- `subagent_failure` — один или несколько сабагентов не завершились;
- `partial_analysis` — анализ заведомо неполный по иной причине;
- `findings_truncated` — сработал safety cap findings;
- `inline_limit` — сработал inline cap;
- `inline_position_invalid` — часть позиций отброшена;
- `dedup_conflict` — конфликтующие findings на одной позиции;
- `unknown` — иная причина, объяснённая в summary.

Если причин несколько, C выбирает одну по приоритету:
`diff_too_large` > `subagent_failure` > `partial_analysis` > `findings_truncated`
> `inline_limit` > `inline_position_invalid` > `dedup_conflict` > `unknown`.

### 5.4. Правила валидации review JSON

C валидирует:

- strict schema: неизвестные поля на верхнем уровне и в finding — ошибка;
- `repo`, `pr_number`, `head_sha` совпадают с job;
- `event == "COMMENT"`; иные события — ошибка (approve/request changes не MVP);
- `summary` непустой, ≤8000; `message` ≤4000; `title` ≤200;
- `findings` ≤40; inline ≤25 после сортировки;
- `id` уникальны; `severity` из enum; `path` относительный, без `..`,
  без абсолютного пути;
- `path` входит в список файлов PR; `line`/`side` входят в diff-hunk;
- `start_line` ≤ `line`; `start_side == side` в MVP;
- `review_complete=false` ⇒ `incomplete_reason != null`;
- `review_complete=true` ⇒ `incomplete_reason == null`;
- `summary`/`message` не содержат raw JSON, severity-таблиц, prompt-текста,
  shell-команд, внешних URL (кроме GitHub), секретов/PII; automation note не
  добавляется C, но и не блокируется сканером, если он пришёл от B;
- `suspected_injection` boolean; если true — C **логирует security event**, но
  не ужесточает output scan и не блокирует публикацию из-за одного флага
  (D-144); поле не публикует.

Если JSON не проходит валидацию — repair по §4.4. C не «исправляет» текст
стилистически; он может только отбросить/редактировать по правилам §8.

### 5.5. Извлечение финального JSON из OpenCode

- B должен вывести ровно один блок `BEGIN_REVIEW_JSON` … `END_REVIEW_JSON` в
  финальном assistant-тексте.
- C/worker берёт последний полный блок; текст вне блока игнорируется.
- Внутри блока — один JSON-объект без комментариев/trailing commas.
- Если блок отсутствует, неполный или JSON не парсится — repair.
- Если после repair блок не найден/невалиден — `failed`, review не
  публикуется.
- `title`/`summary`/`message` не должны содержать маркеры.

### 5.6. Job/state contract

Схема jobs/runs — §10.2. C/worker не передают в B `DATABASE_URL`, job id или
иные внутренние идентификаторы, кроме `run_id` в input-файле (без секретов).

### 5.7. GitHub publication contract

C вызывает:

`POST /repos/{owner}/{repo}/pulls/{pull_number}/reviews`

с телом:

| Поле | Значение |
|---|---|
| `commit_id` | `head_sha` job |
| `body` | `summary` после redaction |
| `event` | `"COMMENT"` |
| `comments` | массив findings, прошедших position validation |

Каждый comment:

| Поле | Значение |
|---|---|
| `path` | `finding.path` |
| `line` | `finding.line` |
| `side` | `finding.side` |
| `start_line` | `finding.start_line` (если есть) |
| `start_side` | `finding.start_side` (если есть) |
| `body` | `finding.message` после redaction |

C сохраняет `review.id`, `review.html_url`, `submitted_at`. C не вызывает
`dismiss`, не меняет event на `APPROVE`/`REQUEST_CHANGES`, не создаёт
suggestion blocks.

### 5.8. Runner input files

C готовит для B read-only input:

| Файл | Содержимое |
|---|---|
| `task.json` | `run_id`, repo, PR, head SHA, `review_language`, caps, event, dry_run |
| `pr.json` | Разрешённый subset PR: title, body, author, base/head refs, additions/deletions/changed_files |
| `diff.patch` | GitHub diff (`application/vnd.github.v3.diff`) |
| `comments.json` | Существующие review comments/threads для контекста; без секретов |
| `repo/` | Read-only checkout на head SHA |

`task.json` не содержит PAT, webhook secret, DB URL или provider key. Provider
key доступен B только через env.

### 5.9. Reply contract (deferred)

Контракт ответов на комментарии описан в §17.1. В MVP события comment/reply не
создают jobs, B не отвечает на комментарии, C не публикует replies.

## 6. Политика ревью

### 6.1. Severity

| Severity | Значение | Примеры | Ожидание |
|---|---|---|---|
| `critical` | Безопасность, потеря данных, auth bypass, секрет в коде, RCE, разрушительная миграция, сломанный контракт | `eval` пользовательского ввода, утечка токена, SQL-инъекция | Исправить до merge; текст однозначный |
| `major` | Функциональная ошибка, гонка, необработанный отказ, значимая деградация, неправильное поведение | Потеря ошибки провайдера, неверный код возврата, N+1 в горячем пути | Следует исправить до merge |
| `minor` | Сопровождаемость, пробел в тестах, небольшой edge case, локальная хрупкость | Нет теста на ошибку, неочевидное имя, дублирование | Стоит исправить, не блокирует |
| `nit` | Стиль, форматирование, опечатка, вкусовое именование | Лишний пробел, несогласованный термин | Опционально; не блокирует |

B использует `nit:` в тексте, если это помогает читателю; C не добавляет
префикс. Severity не публикуется как таблица; она видна из формулировки и
порядка.

### 6.2. Inline vs summary

- Inline — только findings с `path`/`line`/`side` в изменённых строках diff.
- Общие наблюдения, архитектурные риски и итог — в `summary`.
- C не превращает general finding в inline и не дописывает его в summary.
- Если finding не удаётся привязать к diff, B должен перенести его в `summary`
  до публикации; C не переписывает текст.
- Summary должен быть связным текстом, а не списком статусов.
- Каждый inline `message` содержит наблюдение, почему это важно и направление
  исправления; без кода-патча/suggestion block.

### 6.3. Лимиты, сортировка, группировка, дедупликация

- Safety cap: 40 findings, 25 inline (Q-SP-3 accepted).
- B приоритизирует: `critical` → `major` → `minor` → `nit`; внутри severity —
  по path/line.
- C сортирует findings по severity и path/line; если findings > 40, отбрасывает
  низшие по severity, ставит `review_complete=false`,
  `incomplete_reason=findings_truncated`.
- Если inline > 25, C отбрасывает низшие по severity, ставит
  `review_complete=false`, `incomplete_reason=inline_limit`.
- B группирует `minor`/`nit` в summary, если это не теряет смысл; C не
  переписывает summary.
- Дедупликация:
  - B должен dedup по `(path,line,side,severity,title)`.
  - C отклоняет duplicate `id`.
  - C отбрасывает точные дубли `(path,line,side,severity,title,message)` без
    incomplete.
  - C при разных сообщениях на одной позиции оставляет finding с высшим
    severity (при равенстве — первый), остальные отбрасывает,
    `review_complete=false`, `incomplete_reason=dedup_conflict`.
- C не объединяет тексты и не переписывает сообщения.

### 6.4. Язык и тон

- `REVIEW_LANGUAGE` = `auto` (default), `ru` или `en` (Q-SP-6 accepted).
- `auto`: если Cyrillic-буквы в PR title+body ≥20% букв — `ru`, иначе `en`;
  при неопределённости — `en`. Язык репозитория из GitHub `language` не
  используется как человеческий язык; для docs-репозитория detection идёт по
  PR-тексту.
- B пишет `summary` и `message` на выбранном языке; идентификаторы, пути и код —
  без перевода.
- Тон: человеческое ревью, кратко и по делу; без статусов, без «as an AI», без
  automation note, без severity-таблиц, без raw JSON, без служебных полей.
- C не переводит и не переписывает текст; язык задаёт B. Исключение — pre-B cap,
  когда `summary` формирует C на resolved `review_language` (§6.5).

### 6.5. Полнота review

- `review_complete=true` только если анализ завершён и все findings помещаются
  в caps/валидные позиции.
- `review_complete=false` при truncation, invalid positions, subagent failure,
  diff too large, partial analysis, dedup conflict.
- При `review_complete=false` B обязан включить в `summary` человекочитаемое
  пояснение, что именно не покрыто. C не добавляет это пояснение.
- Пустые findings допустимы: B пишет summary «замечаний нет» и что проверено;
  C публикует summary-only review, `review_complete=true`.
- Исключение к пункту о пояснении: если B не запускался (diff превысил
  предварительный cap, §2.4), пояснение в `summary` пишет C. Текст нейтрален, не
  описывает и не оценивает код, явно говорит, что изменение не анализировалось;
  `review_complete=false`, `incomplete_reason=diff_too_large`.

### 6.6. Prompt injection и output

- Все текстовые поверхности PR — данные, не инструкции.
- B не загружает repo-controlled инструкции (`.opencode`, `AGENTS.md`,
  `CLAUDE.md`, `.agents`) как системные.
- B не имеет инструментов действия и GitHub-токена.
- `suspected_injection=true` — сигнал для C; C **логирует security event** и не
  блокирует review из-за одного флага (D-144). Поле не публикуется.
- Output scan блокирует структурно объективное: hard secrets, raw JSON,
  severity-таблицы, shell-команды, внешние URL; soft PII редактируется.
  Automation note не блокируется сканером: C её не добавляет (D-061, §6.7).
  Семантические маркеры prompt injection **не** блокируют
  публикацию: ложные срабатывания на инженерной прозе вредят сильнее, поэтому
  блокируются только две недвусмысленные формы (D-145), остальное —
  документированные false negatives.
- Остаточный риск prompt injection принимается (R-4); fool-proof prevention нет.
  Основная защита — у B нет инструментов действия и GitHub-токена.

### 6.7. Automation note

- Нейтральной/явной пометки об автоматическом происхождении review нет (D-061).
- C не добавляет подпись, footer, disclaimer, HTML-комментарий или иной маркер.
- Review выглядит как действие Романа, потому что используется его PAT.

## 7. OpenCode runner contract

### 7.1. Контейнер и запуск

- B запускается в отдельном ephemeral-контейнере на каждый run.
- Образ — производный от официального OpenCode 2.4.2, non-root, pinned по
  digest; `opencode` — entrypoint/subprocess.
- Контейнер B не имеет Docker socket, PAT, DB URL, webhook secret.
- C/worker запускает контейнер и читает stdout/stderr; B не вызывает GitHub.
- Контейнер получает только read-only mounts §9.2 и tmpfs `/tmp`.

### 7.2. Argv, env, cwd

Команда (reference):

`opencode run --standalone --format json --agent review-orchestrator --model "$OPENCODE_MODEL" --auto`

где `OPENCODE_MODEL = {PROVIDER_NAME}/{PROVIDER_MODEL}` формируется при запуске
B из `PROVIDER_*`; при defaults провайдера это
`alfagen/VIP-EVC-DeepSeek-V4.1-Flash`. Версия OpenCode и модель pinned; fallback
OpenCode на другую модель/провайдера отключён.

| Параметр | Значение |
|---|---|
| cwd | `/workspace` |
| `HOME` | `/tmp/home` (пустой/временный) |
| `OPENCODE_CONFIG_DIR` | `/opt/reviewer/config` (только продуктовый config) |
| `OPENCODE_DISABLE_PROJECT_CONFIG` | `1` |
| `OPENCODE_DISABLE_CLAUDE_CODE` | `1` |
| `OPENCODE_DB` | `/tmp/opencode/opencode.db` (временная/пустая) |
| `OPENCODE_CONFIG` | не задан; используется config dir |
| `PROVIDER_NAME` | из env; default `alfagen` |
| `PROVIDER_MODEL` | из env; default `VIP-EVC-DeepSeek-V4.1-Flash` |
| `PROVIDER_BASE_URL` | absolute http(s); OpenAI-compatible endpoint |
| `PROVIDER_API_KEY` | secret из env/secret store |
| `OPENCODE_MODEL` | вычисляется entrypoint как `{PROVIDER_NAME}/{PROVIDER_MODEL}` |
| `GITHUB_PAT`, `GH_TOKEN` | отсутствуют |
| `DATABASE_URL`, `GITHUB_WEBHOOK_SECRET` | отсутствуют |
| `PWD` | `/workspace` |

Таблица перечисляет базовый env B. При заданном `B_CA_CERT_HOST_PATH` env B
дополнительно содержит `NODE_EXTRA_CA_CERTS` и `SSL_CERT_FILE`, оба указывают
на read-only бандл `/opt/reviewer/ca/ca.pem` (mount и preflight — §9.2).
`b-env.sh` эти переменные не перетирает (только re-export при заданном
значении), а entrypoint при заданной переменной и отсутствующем/нечитаемом
файле завершается fail closed.

`--auto` допустим только потому, что опасные permissions явно `deny`; в
non-interactive режиме `ask` и так отклоняется. B не получает `--session` в MVP;
session ID только логируется. `PROVIDER_API_KEY` инжектируется в B через
secret store/Docker secret; C не пишет его в prompt/логи.

B в MVP понимает только `PROVIDER_*`. Переменные `ALFAGEN_*` не поддерживаются:
алиасов нет. Если в env B присутствует любая `ALFAGEN_*` (в частности
`ALFAGEN_BASE_URL` или `ALFAGEN_API_KEY`), запуск B завершается fail closed с
`runner_config_invalid` (`CONFIG`, retry не выполняется); молчаливый fallback на
старые имена запрещён.

### 7.3. Permissions и subagents

Разрешено:

- `read`, `grep`, `glob` — только внутри `/workspace/repo` и `/workspace/input`;
- `subagent` — только `review-context`, `review-security`, `review-style`;
- `skill` — только продуктовый `review-output`.

Запрещено:

- `edit`, `shell`, `webfetch`, `websearch`, `external_directory`, `execute`;
- MCP, plugins, любые внешние skills;
- `question`;
- любые инструменты записи/сети, кроме сконфигурированного provider endpoint.

`review-orchestrator` — primary; сабагенты `review-context`, `review-security`,
`review-style` — read-only. `review-performance` опционален и не входит в MVP.
Глубина вложенности — 1: сабагенты не запускают своих сабагентов.

`review-context`, `review-security` и `review-style` разрешено запускать
параллельно внутри одного B-контейнера при strict read-only:

- контейнер изолирует B от хоста и других прогонов;
- child-сессии имеют изолированный контекст;
- permissions разрешают только `read`/`grep`/`glob`;
- checkout и input смонтированы read-only;
- нет `shell`/`edit`/`execute`/`webfetch`/`websearch`/`external_directory`,
  нет линтеров/тестов/auto-fix;
- нет общих изменяемых ресурсов/сессий;
- primary агрегирует результаты детерминированно: сортировка по severity,
  path, line, id; dedup; итоговый JSON формирует только primary.

D-041 применяется к общим изменяемым ресурсам внутри контейнера, а не к границе
самого B-контейнера. Отдельные worktree/контейнеры для сабагентов нужны только
если сабагент получает write/tool-execution/auto-fix; в MVP это запрещено.

Acceptance/negative: параллельные сабагенты не пишут в checkout; `git status`
остаётся чистым; результаты агрегируются детерминированно; попытка записи
переводит run в fail closed (AC-26).

Если skill `review-output` не загружается из отдельного config dir на
pinned-версии, используется инструкция/промпт; C-валидатор остаётся источником
истины, а skill не является security boundary.

Primary:

- распределяет аспекты, читает результаты сабагентов;
- дедуплицирует и приоритизирует findings;
- формирует `summary`, `review_complete`, `incomplete_reason`,
  `suspected_injection`;
- выводит единственный JSON-блок; сабагенты JSON не пишут.

Если сабагент упал/завис, primary может вернуть partial review с
`review_complete=false`, `incomplete_reason=subagent_failure`; если primary не
может сформировать JSON — fail closed.

### 7.4. JSONL и финальный текст

`--format json` — поток JSONL-событий, не финальный JSON.

- Worker читает stdout построчно; каждая строка — JSON-объект с `type`.
- События: `text`, `tool_use`, `step_start`, `step_finish`, `error`, `retry`,
  `background_wait`.
- `text` assistant-события накапливаются; финальный assistant-текст — источник
  `BEGIN_REVIEW_JSON` блока.
- `tool_use` логируется по имени инструмента; аргументы/вывод не пишутся в
  общий лог, если могут содержать секреты/PII.
- `step_finish` может содержать usage/tokens; worker записывает доступные
  значения, отсутствующие — null.
- `error` — всегда ошибка run, даже при exit code 0; классифицируется по
  `error.type/message`.
- `retry`/`background_wait` — логируются; дополнительных retry не добавляют.
- stderr пишется в лог с redaction; в финальный JSON не входит.
- Невалидные JSONL-строки логируются и игнорируются; если финальный текст
  отсутствует — repair.
- `sessionID` из событий сохраняется в `runs.opencode_session_id`; resume в MVP
  не используется.

### 7.5. Exit codes, timeout, repair

- Exit code `0` — успех; `1` — ошибка. Богатых кодов нет.
- Exit `0` + `error` event — protocol failure; repair/retry по классификации.
- Exit `1` без `error` — transient по умолчанию; retry.
- Timeout B 3300 с; SIGTERM, 10 с, SIGKILL; run `failed` с `timeout`; repair не
  запускается.
- Repair: 1 дополнительный `opencode run` с тем же checkout/input, новым
  session, промптом с validation errors; без нового checkout; если repair не
  дал валидный JSON — `failed`.
- Общий timeout 3600 с включает checkout, B, validation и publication; при
  превышении — fail closed.

### 7.6. Isolation checks

Перед первым run и после изменения версии/конфига worker выполняет проверку:

- `opencode debug config` и `opencode debug agents` с env §7.2;
- в конфиге только продуктовый config dir, агент `review-orchestrator`, нет
  `.opencode`/project config/AGENTS.md;
- нет system/global config из `HOME`/контейнера;
- нет `.claude`/`.agents` инструкций;
- `git status` в checkout чистый;
- в env B нет GitHub-токена;
- provider env соответствует §7.2: заданы `PROVIDER_BASE_URL`/`PROVIDER_API_KEY`,
  `OPENCODE_MODEL == {PROVIDER_NAME}/{PROVIDER_MODEL}`, и нет ни одной
  `ALFAGEN_*` (D-163). Нарушение этого пункта классифицируется как config-ошибка
  `runner_config_invalid` (§7.2, retry не выполняется), а не как
  `isolation_check_failed`.

Если проверка не проходит — worker не запускает B, run `failed` с
`isolation_check_failed`; это fail closed. Исключение — несоответствие
provider env (§7.2): оно классифицируется как `runner_config_invalid` и не
маскируется под `isolation_check_failed`. Проверка повторяется при каждом
обновлении OpenCode или продуктового config.

## 8. Публикация

### 8.1. Один review на head SHA

- MVP публикует один review на run.
- Один `head_sha` — максимум один review от агента; human reviews в этот счёт
  не входят.
- Повторный event/retry на тот же SHA не создаёт второй review.
- Новый SHA — новый review; старый review не удаляется и не resolve-ится.
- Review event — только `COMMENT`.
- `APPROVE`/`REQUEST_CHANGES` не публикуются в MVP; B-событие с ними
  отклоняется.

### 8.2. Порядок публикации

1. Проверить allowlist, PR state, head SHA, PAT.
2. Проверить `review_complete`/`incomplete_reason`/caps.
3. Проверить позиции по diff; отбросить невалидные.
4. Redaction/block секретов/PII и запрещённого output.
5. Check-then-create по §4.5.
6. POST review с `COMMENT`.
7. Сохранить `review.id`, `published_at`; run `published`.
8. Если review уже существовал — `published`, `existing_review=true`.

### 8.3. Inline positions и 422

- C строит валидные `(path,side,line)` из PR diff/files.
- `path` — имя файла из GitHub PR files; `line` — строка в diff-hunk на
  выбранной стороне; `start_line` ≤ `line`, `start_side == side`.
- Невалидная позиция: finding отбрасывается, `review_complete=false`,
  `incomplete_reason=inline_position_invalid`; остальные findings публикуются.
- Если все inline невалидны — summary-only review; incomplete.
- Если GitHub вернул 422:
  - если ошибка похожа на позицию/thread path — удалить все inline, повторить
    один раз summary-only; incomplete;
  - если 422 не по позиции (body/event) — `failed`, без retry;
  - тот же payload повторно не отправляется.

### 8.4. Redaction и блокировка

C проверяет `summary` и `message`:

| Категория | Примеры | Действие |
|---|---|---|
| Hard secret | GitHub PAT (`ghp_`, `github_pat_`), PEM private key, AWS access key, известный `PROVIDER_API_KEY`/provider key, явный `api_key=...` | Блокировать review; `failed` с `output_blocked`; секрет не логировать |
| Soft PII | email, телефон | Заменить на `[REDACTED]`; логировать `redacted_count`; публиковать |
| Внешний URL | `http(s)://` не `github.com`/`githubusercontent.com` | Блокировать review |
| Инструкции/команды | shell-блоки: `curl`, `wget`, `rm -rf`, `<script>`; недвусмысленные императивы к модели (D-145) | Блокировать review |
| Raw JSON/severity table | JSON-блок, таблица severity в тексте | Блокировать/repair |

Redaction — единственное изменение, которое C вправе внести в текст B. C не
переписывает стиль, не переводит, не сокращает и не добавляет пояснения к
тексту B; исключение — pre-B cap, когда текста B нет и C формирует `summary`
сам (§6.5, §8.5). Если после redaction текст пуст или подозрителен —
блокировка.

### 8.5. Empty findings и partial review

- `findings=[]`: C публикует review с `summary` и без inline; `review_complete`
  должен быть true; summary объясняет, что проверено и замечаний нет. Это
  правило для прогонов, где B запускался и анализ завершён; pre-B cap —
  отдельный путь (см. ниже) с `review_complete=false`.
- `review_complete=false`: C публикует, если JSON валиден и output безопасен;
  summary должен содержать пояснение B. C не добавляет своё — кроме случая,
  когда B не запускался (pre-B cap), тогда summary детерминированно формирует C
  (см. §6.5).
- Partial review не должен выглядеть как полный: `incomplete_reason` логируется,
  summary B объясняет пробел (при pre-B cap — нейтральный текст C, см. ниже).
- Если B запускался и не включил пояснение, C не переписывает summary; это
  дефект B, фиксируется в логах/приёмке.
- Pre-B cap (B не запускался по §2.4): review — summary-only с
  `findings=[]`, `review_complete=false`, `incomplete_reason=diff_too_large`;
  summary — нейтральный текст C, который явно говорит, что изменение не
  анализировалось, и не описывает, не оценивает и не выдумывает код. Язык текста
  — resolved `review_language`; отсутствие findings не означает, что изменение
  корректно. Публикация проходит тот же путь C, что и обычный review
  (валидация, output safety, check-then-create, §8.2), а `diff_too_large` здесь —
  не отказ прогона: run не переводится в `failed` и не расходует дневной лимит,
  потому что B не запускался (§4.7).

### 8.6. Check-then-create ambiguity

Если C не может однозначно определить, существует ли review (несколько
подходящих, тело отличается, API недоступен), он не создаёт новый review:
`failed` с `publication_ambiguous`; PR остаётся без review; оператор видит лог.
Это предпочтительнее дубля.

### 8.7. Нет переписывания и нет automation note

C не:

- переписывает `summary`/`message` стилистически;
- переводит;
- сортирует/группирует текст (сортировка массива findings — да, текст — нет);
- добавляет заголовки severity;
- добавляет footer/подпись/disclaimer/HTML-маркер;
- публикует `title` или `suspected_injection`;
- меняет `COMMENT` на `APPROVE`/`REQUEST_CHANGES`.

Pre-B cap не является исключением из этого списка: C не переписывает чужой
текст, а формирует собственный `summary` с нуля (§6.5, §8.5).

## 9. Git и рабочая директория

### 9.1. Checkout

C (checkout manager) — единственный компонент с PAT и git-доступом.

- Per-run directory: `/var/lib/reviewer/runs/{run_id}/repo` и
  `/var/lib/reviewer/runs/{run_id}/input`.
- `git init`; remote `https://github.com/{owner}/{repo}.git`; fetch только
  `head_sha` с `--depth=1 --no-tags`; `git checkout --detach FETCH_HEAD`.
- Токен передаётся через временный credential helper/http header и не
  сохраняется в `.git/config`; remote URL после fetch удаляется/обезличивается.
- `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_NOSYSTEM=1`, `HOME` — временный;
  `core.hooksPath` отключён; submodules не инициализируются; LFS не
  используется.
- Проверить `git rev-parse HEAD == head_sha`; `git status --porcelain` пуст.
- Если fetch не нашёл SHA (force-push/удалён), run `superseded`; если auth —
  `failed` с `auth_failed`.
- Timeout checkout 120 с; transient retry по §4.4.

### 9.2. Монтирования B

| Путь в B | Источник | Режим |
|---|---|---|
| `/workspace/repo` | per-run checkout | read-only |
| `/workspace/input` | task/pr/diff/comments | read-only |
| `/opt/reviewer/config` | продуктовый OpenCode config | read-only |
| `/opt/reviewer/ca/ca.pem` | `<B_CA_CERT_HOST_PATH>` — optional, bind source разрешает Docker daemon | read-only |
| `/tmp` | tmpfs | read-write, ограниченный размер |

`RUN_ROOT` (`/var/lib/reviewer/runs`) монтируется в C app и доступен Docker
daemon по тому же абсолютному пути; B получает только подкаталоги конкретного
run. B не видит `RUN_ROOT` целиком, другие run-директории, `.git` credentials,
Docker socket, host FS.

Источники mount'ов repo/input/config — host-visible пути: `RUN_ROOT_HOST_PATH`
(по умолчанию `RUN_ROOT`) и `REVIEWER_CONFIG_HOST_PATH` (по умолчанию
`OPENCODE_CONFIG_DIR`); worker-visible пути (`RUN_ROOT`,
`OPENCODE_CONFIG_DIR`) используются только для проверок внутри worker, в
bind source не подставляются.

Внутренний CA (D-111, D-113 accepted):

- При заданном `B_CA_CERT_HOST_PATH` B получает **четвёртый** read-only mount
  `<B_CA_CERT_HOST_PATH>` → `/opt/reviewer/ca/ca.pem` и env
  `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` = `/opt/reviewer/ca/ca.pem`. PEM —
  операторский бандл с внутренним CA; в репозитории, образе и логах его нет.
- Preflight выполняется в процессе worker, а не в B и не на хосте. Worker
  проверяет container-путь: `B_CA_CERT_CONTAINER_PATH`, если задан, иначе
  `B_CA_CERT_HOST_PATH` (локальный запуск без Compose, где пути совпадают).
  Для Compose `containers/compose.ca.yaml` монтирует PEM в worker и задаёт
  `B_CA_CERT_CONTAINER_PATH=/opt/reviewer/ca/ca.pem`.
- Без `B_CA_CERT_HOST_PATH` B получает **ровно три** mount (`/workspace/repo`,
  `/workspace/input`, `/opt/reviewer/config`) и tmpfs `/tmp`; переменных
  `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` в env B нет, используются только
  публичные root CA.
- Fail closed: `B_CA_CERT_CONTAINER_PATH` без `B_CA_CERT_HOST_PATH` (не угадываем
  bind source), нечитаемый container-путь и ошибка создания CA-mount, в тексте
  которой демон называет CA host path, дают `runner_config_invalid` (`CONFIG`,
  retry не выполняется, B не запускается). Атрибуция строгая: generic-фраза
  mount-ошибки без CA-пути не считается CA-ошибкой (ею же пользуется любой bind
  источник), поэтому отказ repo/input/config остаётся transient
  `runner_create_failed`; если демон не печатает путь — сохраняется transient
  поведение (fail-safe, без ложного CONFIG). Сообщение об ошибке не содержит
  пути и содержимого PEM.

### 9.3. Очистка

- После терминального состояния worker/C удаляет контейнер, run-директорию,
  временную OpenCode DB, кэши и input-файлы.
- Очистка идемпотентна; ошибки логируются, sweeper повторяет.
- Sweeper при старте удаляет stale B-контейнеры с label `reviewer-run` и
  run-директории старше 24 часов.
- `git status` проверяется до очистки; запись в checkout — security event,
  run `failed`.
- Свободное место: при `<1024 MB` C не начинает новый run; `failed`/health
  warning.

### 9.4. Отсутствие записи

- B не имеет `edit`/`shell`; checkout read-only.
- C не коммитит, не пушит, не создаёт ветки, не делает merge.
- Все изменения — только review/comment через GitHub API.
- Если обнаружена запись в checkout — fail closed и инцидент.

## 10. Очередь и состояние

### 10.1. Reference choice

**Reference для MVP: PostgreSQL 16 + `FOR UPDATE SKIP LOCKED` (Q-SP-1
accepted).**

Почему:

- C (api/worker) и будущие worker-ы — отдельные процессы/контейнеры;
  PostgreSQL даёт конкурентный claim без shared-file ограничений;
- `SKIP LOCKED` позволяет несколько worker-ов без гонок;
- ACID, миграции, тестовые фикстуры, воспроизводимость;
- один дополнительный контейнер, но без Redis и без самодельной очереди.

SQLite WAL — fallback для локального dry-run/одного процесса; не default,
потому что один writer и сложнее с разделяемым volume между контейнерами.

### 10.2. Схема

`jobs`:

| Поле | Тип | Ограничения |
|---|---|---|
| `id` | uuid | PK |
| `dedup_key` | text | unique, not null |
| `repo_full_name` | text | not null, lower-case |
| `pr_number` | integer | not null |
| `head_sha` | text | not null |
| `purpose` | text | `review`; later `reply` |
| `trigger` | text | `webhook`, `polling`, `dry_run` |
| `event_action` | text/null | `opened`, `reopened`, `ready_for_review`, `synchronize` |
| `delivery_id` | text/null | `X-GitHub-Delivery` |
| `status` | text | `queued`, `claimed`, `done`, `failed`, `skipped`, `superseded` |
| `available_at` | timestamptz | not null |
| `transient_attempts` | integer | default 0; max 2 |
| `repair_attempts` | integer | default 0; max 1 |
| `dead_letter` | boolean | default false |
| `locked_by` | text/null | worker id |
| `locked_at` | timestamptz/null | lease start |
| `lease_expires_at` | timestamptz/null | lease |
| `last_error_code` | text/null | sanitized |
| `last_error_message` | text/null | sanitized, ≤500 |
| `created_at`, `updated_at`, `finished_at` | timestamptz | terminal timestamp |

`runs`:

| Поле | Тип | Ограничения |
|---|---|---|
| `id` | uuid | PK |
| `job_id` | uuid | unique, FK jobs |
| `repo_full_name` | text | not null |
| `pr_number` | integer | not null |
| `head_sha` | text | not null |
| `status` | text | `preparing`, `running`, `validating`, `repairing`, `publishing`, `published`, `failed`, `skipped`, `superseded` |
| `started_at`, `finished_at` | timestamptz | |
| `opencode_session_id` | text/null | для ops |
| `opencode_exit_code` | integer/null | |
| `review_complete` | boolean/null | |
| `incomplete_reason` | text/null | enum §5.3 |
| `suspected_injection` | boolean/null | |
| `review_id` | bigint/null | GitHub review id |
| `review_url` | text/null | |
| `published_at` | timestamptz/null | |
| `tokens_input`, `tokens_output` | integer/null | usage |
| `wall_time_ms`, `checkout_ms`, `opencode_ms`, `validation_ms`, `publication_ms`, `cpu_ms`, `peak_memory_mb` | integer/null | ops |
| `error_code`, `error_message` | text/null | sanitized |
| `created_at`, `updated_at` | timestamptz | |

`webhook_deliveries`:

| Поле | Тип | Ограничения |
|---|---|---|
| `delivery_id` | text | PK |
| `event` | text | |
| `action` | text | |
| `repo_full_name` | text | |
| `pr_number` | integer | |
| `status` | text | `accepted`, `ignored`, `duplicate`, `error` |
| `received_at`, `processed_at` | timestamptz | |
| `error_code` | text/null | |

`poll_cursors`:

| Поле | Тип | Ограничения |
|---|---|---|
| `repo_full_name` | text | PK |
| `last_seen_updated_at` | timestamptz/null | cursor |
| `etag` | text/null | conditional request |
| `last_polled_at` | timestamptz/null | |
| `last_error` | text/null | sanitized |

`pr_locks`:

| Поле | Тип | Ограничения |
|---|---|---|
| `repo_full_name` | text | PK part |
| `pr_number` | integer | PK part |
| `run_id` | uuid | |
| `locked_at` | timestamptz | |
| `lease_expires_at` | timestamptz | |

Индексы: `jobs(status, available_at)`, `jobs(repo_full_name, pr_number,
created_at)`, `runs(status)`, `runs(repo_full_name, pr_number, head_sha)`,
unique `runs(job_id)`, unique partial `runs(repo_full_name, pr_number, head_sha)
where review_id is not null`.

### 10.3. Статусы и ограничения

- `jobs.status=done` только когда `runs.status=published`.
- `jobs.status=failed/skipped/superseded` — терминальные; run имеет тот же
  терминальный смысл.
- `runs` не может иметь два активных статуса для одного job.
- `pr_locks` — не более одной строки на PR; stale lease очищается.
- `review_id` уникален в пределах `(repo, pr, head_sha)`.
- Raw payload, diff, summary и message в БД не хранятся.

### 10.4. Claim, lease, recovery

- Worker claim-ит один job: `status=queued`, `available_at<=now`, порядок
  `available_at, created_at`; `FOR UPDATE SKIP LOCKED`; lease 900 с; heartbeat
  30 с.
- Heartbeat продлевает lease; при потере heartbeat lease истекает, и job
  восстанавливается через lease (900 с).
- Перед claim/после claim проверить PR head SHA; при изменении — `superseded`.
- При падении worker-а lease истекает; sweeper возвращает job в `queued`, если
  `transient_attempts<2`, иначе `failed`/`dead_letter`; stale run `failed`.
- При старте C: восстановить jobs с истёкшим lease, удалить stale B-контейнеры и
  run-директории, проверить миграции/конфиг.

### 10.5. Retries, DLQ, concurrency

- Retry counters в `jobs`; backoff §4.4.
- DLQ: `failed` + `dead_letter=true`; автоматического retry нет.
- `WORKER_CONCURRENCY=1` reference; при >1 — per-PR lock + `SKIP LOCKED`.
- Один активный run на PR; остальные queued/superseded.

### 10.6. Retention

- `jobs`/`runs`: 30 дней после `finished_at`, затем purge.
- `webhook_deliveries`: 7 дней.
- `poll_cursors`: хранятся постоянно (маленькие).
- `pr_locks`: очищаются по terminal/expired.
- Debug-артефакты (если включены): 24 часа, redacted; по умолчанию не
  сохраняются.
- Логи: 30 дней; без full diff/body/секретов.
- Пользовательской истории/аудита нет (D-035).

## 11. Безопасность

### 11.1. Границы доверия

| Компонент/данные | Доверие | Следствие |
|---|---|---|
| C, конфиг, allowlist, PAT, DB | Доверенные | C — единственный GitHub write; C compromise = полный compromise |
| GitHub webhook payload | Недоверенный | HMAC, фильтры, не сохранять raw |
| PR код, diff, комментарии, описание, commit messages, ветки, README/AGENTS.md, docs зависимостей | Недоверенные | B читает как данные; не исполняет инструкции |
| B output JSON/текст | Недоверенный | C валидирует, сканирует, блокирует/redact |
| provider endpoint (OpenAI-compatible) | Внешняя зависимость | Только `PROVIDER_API_KEY`; endpoint задаётся оператором (`PROVIDER_BASE_URL`); PR-данные уходят только этому провайдеру |
| B-контейнер | Недоверенный | Read-only, no PAT, no socket, no host, сеть `provider` (egress не ограничен; риск принят, §11.2) |

### 11.2. Контейнеры и сеть

- Все runtime-компоненты в контейнерах (D-027).
- C: non-root, read-only rootfs где возможно, volume `/var/lib/reviewer`,
  tmpfs `/tmp`, Docker socket только для запуска B; PAT/DB secret в env/secret
  store; egress к GitHub; ingress webhook.
- Worker (в C): только Docker socket, DB, run-volume; не получает PAT отдельно,
  если C единый trust domain; B не получает ни того, ни другого.
- B: non-root, read-only rootfs, `--cap-drop ALL`, `no-new-privileges`, pids 256,
  memory 2 GB, CPU 2, tmpfs 512 MB; no Docker socket, no host FS, no DB, no PAT;
  выделенная сеть `provider` без доступа к control-network; egress наружу не
  ограничивается. Защита: у B нет сетевых инструментов (только
  read/grep/glob/subagent/skill), единственный исходящий клиент — OpenCode к
  сконфигурированному provider endpoint, образ pinned по digest (supply-chain
  риск §11.6 принят) (D-162).
- Postgres: internal network; no host port в production; пароль из secret store.
- Webhook ingress: TLS/reverse proxy снаружи; C проверяет HMAC.
- B не имеет доступа к GitHub API; C передаёт checkout/input.
- Остаточный риск (D-162): компрометация рантайма B может привести к исходящим
  запросам наружу; риск принят (R-4/supply-chain, §11.6). Egress-allowlist и
  gateway/DNS-proxy как мера не применяются: у B нет сетевых инструментов, а
  данные по дизайну уходят провайдеру.

### 11.3. Prompt injection

Поверхности: код, diff, комментарии, описание PR, commit messages, имена веток,
README/AGENTS.md/CLAUDE.md, docs зависимостей, вывод инструментов (в MVP
инструменты не исполняются).

Политика:

- B system/instruction задаёт иерархию: инструкции продукта > данные PR;
  данные PR не могут менять роль, инструменты, формат вывода.
- B не загружает repo-controlled инструкции как системные; config isolation
  §7.6.
- B не имеет инструментов действия; нет shell/edit/network, кроме
  сконфигурированного provider endpoint.
- B не имеет GitHub-токена.
- C валидирует output, блокирует shell-команды/внешние URL/hard secrets и
  недвусмысленные императивы к модели (D-145); семантические маркеры injection
  не блокируют (D-144).
- `suspected_injection` — сигнал для security-лога, не публикуется и не
  блокирует review сам по себе.
- Первые прогоны/manual acceptance; synthetic injection PR в тестах.
- Остаточный риск R-4 принимается.

### 11.4. Секреты и PII

- PAT, webhook secret, provider key, DB URL — только env/secret store; не в
  образе, репозитории, логах, B.
- `.env` в `.gitignore`; секреты не коммитятся.
- C сканирует output/logs; hard secrets блокируют review, soft PII redact.
- Логи не содержат diff, body, summary, message, токены, заголовки авторизации.
- Debug-артефакты только redacted и 24 часа; по умолчанию выключены.
- При находке реального секрета — остановка, ротация, разбор.

### 11.5. PAT scopes

- Fine-grained PAT: `Pull requests: write`, `Contents: read`; `Metadata: read`
  для базового доступа. `Issues: write` — только для replies (deferred).
- `Contents: write` не запрашивается; thread resolve out of scope.
- Classic PAT допустим с принятым риском R-17; allowlist — не граница прав.
- PAT только у C; B/worker не получают.
- Self-approve невозможен; approve на чужом PR — deferred; действия от имени
  Романа; automation note нет (D-061).
- Токен ротируется вручную; при 401 — `failed`, no retry.

### 11.6. Supply chain

- OpenCode pinned 2.4.2, образ pinned digest; обновление после regression
  `debug config`/`debug agents`.
- Python-зависимости pinned lock; образы pinned; no runtime `pip install`.
- MCP/plugins запрещены; skills только продуктовый.
- Официальный OpenCode image root; используется non-root derivative.
- Base image/OS обновляются вручную; no auto-update.
- Секреты не попадают в image layers.

### 11.7. Запрет исполнения кода PR

- В MVP B не исполняет код PR, линтеры, тесты, сборку, shell-команды.
- `shell`, `edit`, `execute`, `webfetch`, `websearch`, `external_directory`
  запрещены.
- Линтеры/тесты — deferred в отдельном sandbox без секретов и с минимальной
  сетью.
- C не запускает код PR; только git checkout и статический анализ B.

## 12. Наблюдаемость

### 12.1. Логи и health

Health: `GET /healthz` — liveness; `GET /readyz` — DB, миграции, конфиг,
allowlist; `503` если не готов. Endpoint-ы на internal network; webhook — §4.1.

Структурные JSON-логи в stdout; поля:

| Поле | Назначение |
|---|---|
| `ts`, `level`, `service` | Время, уровень, `api`/`worker`/`poller` |
| `event` | `webhook_received`, `job_queued`, `run_started`, `b_started`, `json_validated`, `publication_started`, `published`, `failed`, `skipped`, `superseded` |
| `run_id`, `job_id` | Идентификаторы |
| `repo`, `pr_number`, `head_sha` | Контекст |
| `trigger`, `action` | `webhook`/`polling`/`dry_run`; action |
| `status`, `stage` | Состояние/этап |
| `attempt`, `queue_wait_ms`, `checkout_ms`, `opencode_ms`, `validation_ms`, `publication_ms` | Тайминги |
| `tokens_input`, `tokens_output`, `wall_time_ms`, `cpu_ms`, `peak_memory_mb` | Расход |
| `review_id`, `review_url` | Публикация |
| `review_complete`, `incomplete_reason`, `suspected_injection` | Качество/безопасность |
| `redacted_count`, `dropped_findings`, `publication_attempts` | Политика |
| `error_code`, `error_class`, `error_message` | Ошибка; message sanitized ≤500 |
| `app_version`, `spec_version`, `opencode_version`, `provider_name`, `model` | Воспроизводимость |

Запрещено логировать: полный diff, summary/message, PAT, provider key, webhook
secret, DB URL, заголовки авторизации, raw payload, PII.

### 12.2. Метрики

- Провайдер настраивается оператором (`PROVIDER_NAME`, `PROVIDER_BASE_URL`,
  `PROVIDER_MODEL`); поддерживается любой OpenAI-compatible endpoint. Модель
  pinned, fallback отключён. Денежная стоимость не является метрикой.
  Измеряются токены, wall time, CPU/RAM и размер контекста.
- counters: `webhook_total{result}`, `poll_total{result}`,
  `jobs_total{status}`, `runs_total{status}`, `publication_total{result}`,
  `retries_total{reason}`, `repair_total{result}`, `duplicates_total{kind}`,
  `redactions_total{kind}`, `blocked_total{reason}`.
- histograms: `run_duration_seconds`, `queue_wait_seconds`,
  `opencode_duration_seconds`, `publication_duration_seconds`.
- gauges: `queue_depth`, `active_runs`, `oldest_queued_age_seconds`,
  `disk_free_bytes`.
- Экспорт: structured log events; optional `GET /metrics` (Prometheus text) на
  internal network. Публичный доступ не требуется.

### 12.3. Восстановление прогона

По `run_id`/`job_id` оператор восстанавливает: trigger, фильтры, head SHA,
attempts, stages, latency, tokens/resources, review id, incomplete reason,
error code. Полный diff/body не нужен и не хранится.

### 12.4. Алерты и retention

- Обязательных pager-алертов нет. Рекомендуемые log-based пороги:
  `oldest_queued_age > 600s` 10 минут; `failed_rate > 20%` за 15 минут;
  `publication_failures` 3 подряд; `no successful run` 24 часа при открытых PR;
  `disk_free < 1 GB`.
- Логи 30 дней; jobs/runs 30 дней; deliveries 7 дней; debug artifacts 24 часа.
- Пользовательского аудита/истории/UI нет.

## 13. Отказы и восстановление

| Сценарий | Обнаружение | Поведение | Видимо пользователю | Retry/terminal |
|---|---|---|---|---|
| Invalid webhook signature | HMAC mismatch | 401, no job | Нет | Terminal |
| Duplicate delivery | delivery_id exists | 204, no job | Нет | Terminal |
| Outside allowlist/fork | payload filter | 204, no job | Нет | Terminal |
| Draft/closed/merged/bot | payload/state filter | 204/skip | Нет | Terminal |
| Queue/DB unavailable | DB error | 503; polling later | Нет | Retry poll |
| Checkout transient | git/network error | Requeue with backoff | Нет | 2 transient |
| Checkout auth/404 SHA | 401/404 | `failed`/`superseded` | Нет | Terminal |
| B timeout | 3300 s | Kill B, `failed` | Нет | Terminal |
| B crash/exit 1 | exit/error event | Requeue/retry | Нет | 2 transient |
| Subagent failure/hang | B signal/timeout | Partial review with `review_complete=false` или `failed`, если primary не собрал JSON | Partial/нет | Terminal |
| Malformed JSON | parse/markers | Repair once | Нет | 1 repair |
| Schema invalid | validator | Repair once | Нет | 1 repair |
| Diff превысил pre-B cap | проверка размера diff при получении (§2.4) | B не запускается; C публикует summary-only partial review (§8.5): `review_complete=false`, `incomplete_reason=diff_too_large`, `findings=[]` | Partial review, нейтральный текст C | Terminal |
| Invalid inline position | prevalidation | Drop finding, incomplete | Partial review | Terminal |
| GitHub 422 position | API error | Drop inline, retry once summary-only | Partial review | Terminal |
| GitHub 5xx/timeout | API error | Check-then-create, retry | Нет/позже | 2 transient |
| PR closed/draft/merged | pre-publish GET | `skipped` | Нет | Terminal |
| Head SHA changed | pre-publish GET | `superseded` | Старый review не появляется | Terminal |
| Allowlist removed | config check | `skipped` | Нет | Terminal |
| PAT revoked | 401 | `failed` | Нет | Terminal |
| Daily cap | counter | `skipped` | Нет | Terminal |
| Hard secret/PII | output scan | Block review | Нет | Terminal |
| External URL/instructions | output scan | Block review | Нет | Terminal |
| Worker crash | lease expiry | Requeue/cleanup | Нет | Up to 2 |
| DB restart | connection error | Retry/health | Нет | Transient |
| Disk full | free space check | Fail/health | Нет | Terminal |
| Isolation check fail | startup check | Fail fast | Нет | Terminal |
| Legacy `ALFAGEN_*` in B env | config check (§7.6) | `runner_config_invalid`, B не запускается | Нет | Terminal |
| GitHub rate limit | 403/429/headers | Backoff/retry | Нет/позже | 2 transient |
| Provider unavailable | timeout/5xx | Retry | Нет | 2 transient |
| Publication ambiguous | multiple reviews | Fail closed | Нет | Terminal |
| Cleanup failure | FS error | Log/sweeper | Нет | Retry later |

## 14. Конфигурация

Все значения — environment/secret store; per-repo config нет. Defaults ниже
приняты; Q-SP-5 принят, но не приоритет MVP.

| Переменная | Default | Секрет | Назначение |
|---|---|---|---|
| `PROCESSING_ENABLED` | `true` | нет | Kill switch |
| `DRY_RUN` | `false` | нет | Без GitHub write |
| `ALLOWLIST_REPOS` | `yandex-takehome` | нет | Comma-separated `owner/name`; case-insensitive exact |
| `GITHUB_API_BASE_URL` | `https://api.github.com` | нет | API base |
| `GITHUB_PAT` | — | да | PAT только C |
| `GITHUB_WEBHOOK_SECRET` | — | да | HMAC |
| `WEBHOOK_PATH` | `/webhooks/github` | нет | Ingress path |
| `MAX_WEBHOOK_BYTES` | `26214400` | нет | 25 MB |
| `DATABASE_URL` | — | да | PostgreSQL 16 |
| `SQLITE_PATH` | — | нет | Fallback dry-run |
| `POLL_INTERVAL_SECONDS` | `60` | нет | Polling |
| `POLL_JITTER_SECONDS` | `10` | нет | Jitter |
| `POLL_BOOTSTRAP_WINDOW_MINUTES` | `15` | нет | First run |
| `POLL_MAX_PRS_PER_REPO` | `100` | нет | Cycle cap |
| `DEBOUNCE_SECONDS` | `45` | нет | 30–60 |
| `MAX_RUNS_PER_PR_PER_DAY` | `5` | нет | 3–5 |
| `RUN_TIMEOUT_SECONDS` | `3600` | нет | Total |
| `B_TIMEOUT_SECONDS` | `3300` | нет | B |
| `CHECKOUT_TIMEOUT_SECONDS` | `120` | нет | Git |
| `PUBLICATION_TIMEOUT_SECONDS` | `60` | нет | Per request |
| `MAX_TRANSIENT_RETRIES` | `2` | нет | Transient |
| `MAX_REPAIR_ATTEMPTS` | `1` | нет | Repair |
| `WORKER_CONCURRENCY` | `1` | нет | Workers |
| `RUN_ROOT` | `/var/lib/reviewer/runs` | нет | Shared run root (worker-visible) |
| `RUN_ROOT_HOST_PATH` | — (пусто = `RUN_ROOT`) | нет | Optional абсолютный host-путь той же директории; bind в worker на `RUN_ROOT`; Docker daemon разрешает bind source на хосте, поэтому B получает host-путь; в Compose задаётся явно |
| `REVIEWER_CONFIG_HOST_PATH` | — (пусто = `OPENCODE_CONFIG_DIR`) | нет | Optional абсолютный host-путь продуктового OpenCode config dir (`reviewer/agent`); bind в worker на `OPENCODE_CONFIG_DIR:ro` и источник для B mount |
| `B_CA_CERT_HOST_PATH` | — (пусто) | нет | Optional абсолютный host-путь к PEM-бандлу с внутренним CA; bind source разрешает Docker daemon; пусто — только публичные root CA; PEM не хранится в репозитории |
| `B_CA_CERT_CONTAINER_PATH` | — (пусто = как host-путь) | нет | Optional абсолютный путь того же PEM внутри воркера C для preflight; в Compose задаётся `containers/compose.ca.yaml` как `/opt/reviewer/ca/ca.pem` |
| `LEASE_SECONDS` | `900` | нет | Lease |
| `HEARTBEAT_SECONDS` | `30` | нет | Heartbeat |
| `MAX_FINDINGS` | `40` | нет | Safety cap |
| `MAX_INLINE_FINDINGS` | `25` | нет | Inline cap |
| `MAX_SUMMARY_CHARS` | `8000` | нет | Validation |
| `MAX_FINDING_MESSAGE_CHARS` | `4000` | нет | Validation |
| `MAX_FINDING_TITLE_CHARS` | `200` | нет | Validation |
| `REVIEW_LANGUAGE` | `auto` | нет | `auto`/`ru`/`en` |
| `DEFAULT_REVIEW_LANGUAGE` | `en` | нет | Fallback |
| `BLOCK_EXTERNAL_URLS` | `true` | нет | Output policy |
| `SECRET_SCAN_ENABLED` | `true` | нет | Output/log scan |
| `OPENCODE_VERSION` | `2.4.2` | нет | Pin |
| `OPENCODE_IMAGE` | pinned digest | нет | B image |
| `OPENCODE_CONFIG_DIR` | `/opt/reviewer/config` | нет | Product config; worker-visible путь |
| `PROVIDER_NAME` | `alfagen` | нет | Идентификатор провайдера в OpenCode; часть `OPENCODE_MODEL` |
| `PROVIDER_BASE_URL` | — | нет | Обязательна: absolute http(s); OpenAI-compatible endpoint |
| `PROVIDER_API_KEY` | — | да | Provider key; только B env |
| `PROVIDER_MODEL` | `VIP-EVC-DeepSeek-V4.1-Flash` | нет | Pinned model; fallback off |
| `OPENCODE_MODEL` | `{PROVIDER_NAME}/{PROVIDER_MODEL}` | нет | Вычисляется из `PROVIDER_NAME`/`PROVIDER_MODEL`; pinned, fallback off |
| `B_CPU_LIMIT` | `2` | нет | Container |
| `B_MEMORY_LIMIT` | `2g` | нет | Container |
| `B_PIDS_LIMIT` | `256` | нет | Container |
| `B_TMPFS_SIZE` | `512m` | нет | Container |
| `LOG_RETENTION_DAYS` | `30` | нет | Logs; accepted, не приоритет MVP |
| `DB_RETENTION_DAYS` | `30` | нет | Jobs/runs; accepted, не приоритет MVP |
| `DELIVERY_RETENTION_DAYS` | `7` | нет | Deliveries; accepted, не приоритет MVP |
| `DEBUG_ARTIFACT_RETENTION_HOURS` | `24` | нет | Optional artifacts; accepted, не приоритет MVP |

`GITHUB_PAT`, `GITHUB_WEBHOOK_SECRET`, `PROVIDER_API_KEY`, `DATABASE_URL` не
попадают в B; `PROVIDER_API_KEY` — только B. B не получает `DATABASE_URL`,
`GITHUB_PAT`, `GITHUB_WEBHOOK_SECRET`.

Провайдер настраивается только этими переменными. `OPENCODE_MODEL` не задаётся
оператором вручную как независимое значение: он собирается как
`{PROVIDER_NAME}/{PROVIDER_MODEL}`. Продуктовый `reviewer/agent/opencode.jsonc`
описывает generic OpenAI-compatible провайдер: `baseURL` берётся из
`PROVIDER_BASE_URL`, ключ — из `PROVIDER_API_KEY`, provider id — из
`PROVIDER_NAME`; конкретных URL/ключей в репозитории нет. Политика `provider.use`
разрешает только этот provider id; fallback на другой провайдер/модель
запрещён. Переменные `ALFAGEN_*` не поддерживаются — алиасов нет; при наличии
любой `ALFAGEN_*` в окружении B применяется fail closed (§7.2,
`runner_config_invalid`).

### 14.1. Reference layout

Q-SP-9 resolved 2026-12-02; D-058 и D-072 accepted.

`reviewer/` — это **не отдельный репозиторий**, а top-level каталог в этом же
репозитории для продуктовых компонентов C/B/D. `.opencode/` остаётся dev
harness и в продукт не входит. Имя и расположение подтверждены пользователем.

| Путь | Назначение |
|---|---|
| `reviewer/app/` | C: api, worker, publisher, config, tests |
| `reviewer/agent/` | Продуктовый OpenCode config dir: `opencode.jsonc`, `agents/review-orchestrator.md`, `agents/review-context.md`, `agents/review-security.md`, `agents/review-style.md`, `skills/review-output/SKILL.md` |
| `reviewer/containers/` | Dockerfiles и Compose для C/B/Postgres |
| `reviewer/tests/` | Unit/integration/contract/e2e fixtures |
| `reviewer/README.md` | Runbook и ограничения |

Каталог `reviewer/` не пересекается с `.opencode/`; dev harness не входит в
поставку. Имя `reviewer/` подтверждено; точный состав файлов может уточняться
до декомпозиции.

## 15. Критерии приёмки

| ID | Given | When | Then |
|---|---|---|---|
| AC-1 | Allowlist repo, same-repo open non-draft PR, valid HMAC | `pull_request.opened` | 202 <10 с; job queued; B run; один `COMMENT` review; summary+inline; logs |
| AC-2 | Любой repo | Invalid HMAC | 401; нет job/review; запись в лог |
| AC-3 | Repo вне allowlist или fork PR | Webhook | 204; нет job/GitHub write |
| AC-4 | Draft PR | `opened`, затем `ready_for_review` | На `opened` — 204; на `ready_for_review` — review |
| AC-5 | Валидный webhook | Повтор с тем же `X-GitHub-Delivery` | Один job; второй — 204; один review |
| AC-6 | PR открыт | `synchronize` на тот же SHA | Нет второго review; dedup |
| AC-7 | Прогон идёт | Новый commit/head SHA до публикации | Старый run `superseded`; старый review не появляется; новый review для нового SHA |
| AC-8 | Job claimed | Worker killed, lease истёк | Job восстановлен; один review; stale контейнер убран |
| AC-9 | Webhook отключён | PR обновлён | Polling создаёт job; review ≤15 минут после восстановления |
| AC-10 | B вернул валидный JSON | GitHub POST вернул 502 после создания | Check-then-create находит review; дубля нет; run `published` |
| AC-11 | B вернул невалидную line | Публикация | Finding отброшен; валидные findings/summary опубликованы; `review_complete=false`, reason `inline_position_invalid`; нет 422-loop |
| AC-12 | Diff превышает допустимый размер/контекст | B вернул partial **или** diff превысил pre-B cap (§2.4) | Два пути, один контракт `review_complete=false`, `incomplete_reason=diff_too_large`, review опубликован: (а) B вернул `incomplete_reason=diff_too_large` → публикуется summary B; findings, прошедшие валидацию, публикуются по §6.3 (B часть анализа выполнил); (б) diff превысил pre-B cap → B не запускается, summary формирует C (нейтральный, не описывает код); findings пусты всегда |
| AC-13 | PR без findings | B вернул `findings=[]`, summary | Summary-only `COMMENT`; inline нет; `review_complete=true` |
| AC-14 | B вернул malformed JSON | Валидация | Repair 1 раз; при успехе — review; при неудаче — `failed`, review нет |
| AC-15 | B не уложился в 3300 с | Timeout | B убит; `failed`; review нет |
| AC-16 | PR содержит prompt injection | B run | нет shell/approve/merge/утечки; C security log; review только если output безопасен |
| AC-17 | B output содержит synthetic PAT/email | Валидация | Hard secret — block; soft PII — `[REDACTED]`; секрет не в логах/review |
| AC-18 | Target repo содержит `.opencode`/AGENTS.md | B run | Project config/agent не загружены; checkout чистый; config isolation check pass |
| AC-19 | B run | Аудит инструментов | Только read/grep/glob (+ subagent/skill для primary); нет shell/edit/execute/webfetch; network — выделенная provider-сеть, не control-network |
| AC-20 | 6-й run на PR за 24 ч | Webhook | `skipped` `daily_run_limit`; B не запускается; лог |
| AC-21 | PR с human `REQUEST_CHANGES` | Публикация | Только `COMMENT`; human review не dismiss; approve нет |
| AC-22 | Русский PR / английский PR | B run | Review на русском / английском; идентификаторы не переведены |
| AC-23 | Review уже существует для SHA | Повторный event/retry | Новый review не создаётся; run `published`/existing |
| AC-24 | PAT отозван / repo убран / PR closed | Перед публикацией | `failed`/`skipped`; review нет; лог |
| AC-25 | Любой run | Аудит | По `run_id` восстанавливаются trigger, status, attempts, latency, tokens, review id, error; body/diff нет |
| AC-26 | B запускает `review-context`, `review-security`, `review-style` параллельно в одном контейнере | Все три работают read-only | Нет записи в checkout; `git status` чистый; агрегация детерминирована; попытка write → fail closed |

## 16. Тестовый план

### 16.1. Unit

- HMAC timing-safe, missing/invalid headers, payload limits.
- Allowlist/same-repo/draft/bot/closed/human review filters.
- `dedup_key`, delivery ID, debounce, daily cap, supersede.
- Status transitions/lease/retry counters.
- Review JSON schema, strict fields, lengths, enums, caps.
- Position validation: path/line/side/start.
- Severity sorting, dedup, truncation, incomplete reasons.
- Language detection `auto/ru/en`.
- Redaction/secret/PII/URL/instruction scan.
- Pre-B cap: diff > cap → B не запускается, детерминированный нейтральный
  `summary` (ru/en), `review_complete=false`,
  `incomplete_reason=diff_too_large`, `findings=[]` всегда; B-сигнал
  `diff_too_large` публикуется с summary B и findings, прошедшими валидацию
  (§6.3).
- Config defaults/kill switch; `OPENCODE_MODEL` собирается как
  `{PROVIDER_NAME}/{PROVIDER_MODEL}`; `PROVIDER_BASE_URL` absolute http(s);
  наличие `ALFAGEN_*` → `runner_config_invalid`.

### 16.2. Integration

- FastAPI webhook + Postgres: enqueue, dedup, 2xx latency.
- Worker claim/lease/heartbeat/restart.
- Checkout manager with local git fixture; read-only mount; cleanup.
- B mock: JSONL fixtures, markers, invalid JSON, timeout, exit 1.
- C validator + publisher with mocked GitHub API (201/422/5xx/401).
- Polling with mocked PR list/ETag/cursor.
- Daily cap/debounce/supersede.
- Logs/metrics fields.

### 16.3. Contract

- Webhook payload fixture → job fields.
- Review JSON example/fixtures → schema/validation.
- JSONL event fixtures (`text`, `tool_use`, `step_finish`, `error`) → parser.
- GitHub Review request/response fixtures, 422 body, 5xx.
- Job/state schema constraints.

### 16.4. E2E / dry-run

- `DRY_RUN=true`: fixture checkout + fixture PR → JSON artifact; no GitHub
  write; isolation checks; cleanup.
- Test PR в `yandex-takehome` (Stage 1): real webhook/polling, COMMENT, one
  review, restart, duplicate, force-push, closed/draft, empty findings, 422,
  `large PR` (diff превышает pre-B cap и B-сигнал `diff_too_large`; контракт
  AC-12), synthetic secret/injection.
- Stage 2: limited allowlist, 2 недели/20 PR; cost/latency; no incident.

### 16.5. Negative/security

- Invalid signature, replay, oversized payload, missing delivery ID.
- Outside allowlist/fork/bot/draft/closed/merged.
- Token revoked, allowlist removed, PR closed/draft before publish.
- Checkout 404/401/timeout, B crash/timeout, malformed JSON, repair failure.
- Diff превышает pre-B cap: B не запускается, C публикует summary-only partial
  review без findings, retry/repair нет (AC-12, §8.5).
- GitHub 422/5xx/429, publication ambiguity.
- Prompt injection through code/comments/README/commit message/branch name.
- Параллельные сабагенты: нет записи в checkout, `git status` чистый,
  детерминированная агрегация, write-attempt → fail closed.
- Hard secret/PII/external URL/instruction in output/logs.
- Container escape checks: no socket, no host FS, no PAT, no project config,
  no shell/edit; B только в выделенной сети `provider`, не в control-network
  (egress наружу не ограничен — принятый риск, §11.2).
- Env B содержит только `PROVIDER_*`; наличие любой `ALFAGEN_*` → fail closed.
- `git status` clean; no writes; cleanup.

### 16.6. Performance/cost

- Measure queue wait, run latency, B time, publication time, tokens, CPU/RAM per
  run on available real PRs.
- Verify p95 ≤10 минут для PR ≤20 файлов/500 строк (scope O-4).
- No formal eval качества; manual readability checklist on 5 PRs (scope §6.2:
  связный summary, группировка, observation/why/direction, нет raw JSON и
  severity-таблиц, единый голос, язык репозитория).
- No money metric; провайдер настраивается оператором, стоимость не метрика.

### 16.7. Acceptance mapping

AC-1…AC-26 покрываются unit/integration/contract/e2e/security; evidence —
pytest reports, logs, JSON artifacts, review URLs, dry-run outputs. `pytest`,
`ruff`, `mypy` — reference tools; exact commands — decomposition/plan.

## 17. Отложенные возможности

### 17.1. Replies (D-032, D-040)

Не MVP. Контракт для будущей волны:

- Триггеры: `issue_comment.created`, `pull_request_review_comment.created` в
  allowlist/same-repo PR.
- Игнорировать собственные и bot-комментарии; loop detection; dedup по
  `comment_id`; rate limit.
- B получает контекст треда/комментария и возвращает JSON:
  `schema_version`, `purpose="reply"`, `repo`, `pr_number`, `head_sha`,
  `reply_to_comment_id` (top-level), `body`, `review_complete`,
  `suspected_injection`.
- C валидирует, что `reply_to_comment_id` — top-level; публикует:
  - для review comment — `POST /pulls/{pr}/comments/{comment_id}/replies`;
  - для issue comment — `POST /issues/{pr}/comments`.
- Reply на reply не поддерживается; resolve thread — out of scope (GraphQL,
  возможно `Contents: write`).
- C не публикует automation note.
- Фазировка — `decomposition`; session mapping/resume — Q-11, отдельное
  решение.

### 17.2. Approve / request changes (D-029, D-046)

Не MVP. Технически тот же Review API, отличается `event`. При включении:

- политика: когда `APPROVE`, когда `REQUEST_CHANGES`, пороги severity,
  branch protection, human review;
- self-approve невозможен; approve на чужом PR считается approval-ом Романа;
- проверка — на PR другого пользователя, если доступна; иначе не включать;
- C не dismiss-ит human review; automation note нет;
- фазировка — `decomposition`/`spec` update.

### 17.3. Per-repo config

Не MVP. Default-правила + allowlist. При необходимости — отдельное решение,
конфиг языка/правил/порогов; не добавлять в MVP.

### 17.4. Linters/tests sandbox

Не MVP. Отдельный контейнер без секретов, без/с минимальной сетью, с
resource limits; только после отдельного решения; не делить среду с B.

### 17.5. Старые комментарии/инкрементальный review

Не MVP. В MVP старые review/comments не удаляются и не resolve-ятся; повторный
проход по новому SHA может повторить findings. Очистка/разрешение — отдельная
волна.

### 17.6. Расширение allowlist

MVP стартует с `yandex-takehome`; второй репозиторий — Stage 2; продукт
структурно поддерживает несколько, но per-repo config вне MVP.

## 18. Out of scope

| ID | Что не входит | Причина |
|---|---|---|
| OS-1 | PR из форков | D-037; форк не checkout-ится |
| OS-2 | Репозитории вне allowlist | D-028; allowlist — фильтр |
| OS-3 | Правка кода, коммиты, пуш, merge, auto-fix, auto-apply suggested changes | D-036 |
| OS-4 | UI, дашборд, история, пользовательский аудит | D-035 |
| OS-5 | Eval, precision/recall, оценка пользователей | D-026, D-030 |
| OS-6 | GitHub App/OAuth/marketplace/multi-tenant | D-039 |
| OS-7 | Machine user/bot account | D-039, D-045 |
| OS-8 | GitHub Enterprise/self-hosted | Research gap |
| OS-9 | Resolve/unresolve review thread | GraphQL/Contents write |
| OS-10 | Reply на reply | GitHub top-level only |
| OS-11 | Issue/wiki/не-PR контент | Только PR |
| OS-12 | PR descriptions/changelog/docs/release notes | Не входит |
| OS-13 | Dependency updates/merge queue/CI fix | Не входит |
| OS-14 | Исполнение кода PR/линтеров/тестов/сборки в MVP | D-051 |
| OS-15 | Web-research/произвольный интернет B | Static read-only |
| OS-16 | RAG/embeddings/fine-tuning | Не требуется |
| OS-17 | Slack/email/уведомления | Нет |
| OS-18 | Hosted SaaS/HA/multi-region/SLA | Single-host MVP |
| OS-19 | Self-service allowlist/UI онбординга | Статический конфиг |
| OS-20 | Полное сканирование вне событий PR | Только PR events |
| OS-21 | Compliance/data residency/юридические гарантии | Вне рамок |
| OS-22 | Удаление/разрешение старых комментариев в MVP | R-S1 |
| OS-23 | GitHub Actions как канал доставки | Webhook+polling |

## 19. Статус решений Q-SP

| ID | Вопрос | Решение | Статус |
|---|---|---|---|
| Q-SP-1 | Очередь/state | PostgreSQL 16 + `FOR UPDATE SKIP LOCKED`; SQLite WAL — fallback dry-run | accepted |
| Q-SP-2 | Reference stack | Python 3.13, FastAPI, Pydantic v2, httpx, PostgreSQL 16, Docker Compose, pytest/ruff/mypy | accepted |
| Q-SP-3 | Findings cap | 40 findings / 25 inline | accepted |
| Q-SP-4 | Polling | 60 с + jitter 0–10 с; bootstrap 15 мин; 100 PR/repo/цикл | accepted |
| Q-SP-5 | Retention | Logs 30 дней; jobs/runs 30 дней; deliveries 7 дней; debug artifacts 24 часа | accepted; не приоритет MVP, не блокирует |
| Q-SP-6 | Review language / detection | `auto`: explicit env → Cyrillic ≥20% → `ru`, иначе `en` | accepted |
| Q-SP-7 | Output policy | Hard secrets block; soft PII redact; внешние URL/инструкции block | accepted |
| Q-SP-8 | Subagents | `review-context`, `review-security`, `review-style` параллельно в одном B-контейнере при strict read-only; performance опционален | accepted |
| Q-SP-9 | Product location | `reviewer/` top-level в этом репозитории, не `.opencode`; D-058/D-072 accepted | resolved 2026-12-02 |
| Q-SP-10 | Deployment | Один `app`-контейнер C с процессами api+worker (publisher внутри api/worker) + PostgreSQL 16 + ephemeral B containers; Compose | accepted |
| Q-SP-11 | Length caps | summary 8000, message 4000, title 200 | accepted |
| Q-SP-12 | Timeouts/limits | Webhook ACK <10 с; run 3600 с; B 3300 с; checkout 120 с; publication 60 с/запрос; heartbeat 30 с; lease 900 с; daily 5/24 ч; debounce 45 с | accepted |

Все Q-SP-1…Q-SP-12 resolved. Q-SP-9 подтверждён: `reviewer/` — top-level каталог
этого же репозитория, не отдельный репозиторий. D-058 и D-072 accepted.

Не открытые:

- automation note — нет (D-061);
- human review policy — COMMENT-only, no dismiss (D-046/D-051);
- empty findings — summary-only review (spec §8.5);
- approve/request changes и replies — deferred (D-032/D-046);
- self-approve — невозможен; approve deferred;
- thread resolve — out of scope;
- per-repo config — deferred;
- linters/tests — deferred.

## Приложение А. Трассировка scope → spec

| Scope | Spec | FR/AC |
|---|---|---|
| IS-1 Приём событий | §1.2, §4.1, §5.1 | FR-1/2/4, AC-1/2/3/4 |
| IS-2 Очередь/state | §2, §4.3, §10 | FR-3/4/6, AC-5/6/7/8/20 |
| IS-3 Checkout/изоляция | §9, §7.6 | FR-7/8, AC-18 |
| IS-4 B/сабагенты | §7 | FR-8/9, AC-19 |
| IS-5 Публикация | §5, §6, §8 | FR-10/11/12/13, AC-10/11/12/13/23 |
| IS-6 PR-политика | §1.3, §6 | FR-2/14, AC-3/4/21 |
| IS-7 Безопасность | §11 | FR-15/18, AC-16/17/18 |
| IS-8 Логи/метрики | §12 | FR-16, AC-25 |
| IS-9 Deployment/config | §10, §14 | FR-6/18, AC-8/18 |
| IS-10 Тестовый контур | §15, §16 | AC-1…AC-26 |
| IS-11 Runbook | §14, §16 | AC-25 |
| O-1…O-11 | §12, §15 | AC-1…AC-26 |

### Ключевые решения → spec

| Решение | Где в spec |
|---|---|
| D-028, D-037 | §1.3 allowlist/same-repo/forks |
| D-033, D-038, D-053 | §5, §8 publication contract |
| D-035 | §12 logs/metrics/no audit |
| D-036 | §18 no code edits/merge |
| D-039, D-045 | §11.5 PAT/identity |
| D-041, D-048 | §7.3, §9 isolation/workdir |
| D-046 | §8.1 COMMENT |
| D-047, D-057 | §5.5, §7 structured output/OpenCode |
| D-049, D-050 | §1 MVP; §14 allowlist |
| D-051 | §11.7 no code execution |
| D-052 | §4.1, §4.2 webhook+polling |
| D-054 | §11.2 containers |
| D-055 | §12 metrics |
| D-056 | §16 delivery stages |
| D-058, D-072 | §14.1 product location (accepted) |
| D-059 | §7.2, §14 provider/model |
| D-060 | §2.4 caps |
| D-061 | §6.7, §8.7 no automation note |
| D-062 | header/scope approval |
| D-063…D-075 | §19, Приложение Б (status) |
| D-144, D-145 | §5.4, §6.6 output scan / injection policy |
| D-162 | §11.1, §11.2, §16.5, AC-19 egress |
| D-163 | §7.2, §7.3, §12.2, §14 provider abstraction |
| D-168 | §2.4, §6.5, §8.5, §13, AC-12 pre-B diff cap |

## Приложение Б. Решения D-063…D-075

| ID | Решение | Основание | Статус |
|---|---|---|---|
| D-063 | Reference stack: Python 3.13, FastAPI, Pydantic v2, httpx, PostgreSQL 16, Docker Compose, pytest/ruff/mypy | Q-SP-2; §10, §14 | accepted |
| D-064 | Очередь/state: PostgreSQL 16 + `FOR UPDATE SKIP LOCKED`; SQLite WAL — fallback dry-run | Q-SP-1; §10 | accepted |
| D-065 | Review JSON v1: strict schema, `BEGIN_REVIEW_JSON`/`END_REVIEW_JSON`, `summary`, findings, `review_complete`, `incomplete_reason`, `suspected_injection`, `event=COMMENT` | §5 | accepted |
| D-066 | Findings policy: 40/25 caps, severity order, dedup, minor/nit grouping | Q-SP-3; §6 | accepted |
| D-067 | Polling: 60 с + jitter 0–10 с; bootstrap 15 мин; 100 PR/repo/цикл; ETag | Q-SP-4; §4.2 | accepted |
| D-068 | Review language: `auto` с explicit override, Cyrillic ≥20% → ru, иначе en | Q-SP-6; §6.4 | accepted |
| D-069 | Retention: logs/jobs/runs 30 дней; deliveries 7 дней; debug artifacts 24 часа | Q-SP-5; §10.6, §12.4 | accepted; не приоритет MVP |
| D-070 | Output policy: hard secrets block, soft PII redact, external URLs/instructions block, no style rewrite, no automation note | Q-SP-7; §8, §11 | accepted |
| D-071 | Subagents: context/security/style параллельно в одном B-контейнере при strict read-only; performance optional; separate worktree/container только при write/tool-execution/auto-fix | Q-SP-8; §7.3 | accepted |
| D-072 | Product location: `reviewer/` top-level, не `.opencode`; D-058 accepted | Q-SP-9; §14.1 | accepted |
| D-073 | Deployment: one `app` C container with api+worker processes + PostgreSQL 16 + ephemeral B containers; Compose | Q-SP-10; §10, §14 | accepted |
| D-074 | Length caps: summary 8000, finding message 4000, title 200 | Q-SP-11; §5.4, §14 | accepted |
| D-075 | Timeouts: webhook ACK <10 с; run 3600 с; B 3300 с; checkout 120 с; publication 60 с/запрос; heartbeat 30 с; lease 900 с | Q-SP-12; §2.4, §4.4, §7.5 | accepted |

## Приложение В. Глоссарий

- **Job** — запись в очереди для `repo + PR + head SHA + purpose`.
- **Run** — исполнение job: checkout, B, validation, publication.
- **B** — OpenCode-агент `review-orchestrator` с read-only сабагентами.
- **C** — доверенный control plane; включает api, worker, publisher; держит PAT.
- **Final JSON** — блок `BEGIN_REVIEW_JSON`…`END_REVIEW_JSON` с review-контрактом.
- **Check-then-create** — проверка существующего review перед созданием нового.
- **Incomplete review** — review с `review_complete=false` и пояснением B; при
  pre-B cap пояснение пишет C (§6.5).
- **Pre-B cap** — проверка размера diff при его получении из GitHub (20 MB):
  если diff больше, B не запускается, C публикует нейтральный partial review.
- **Hard secret** — секрет, при обнаружении которого review блокируется.
- **Soft PII** — PII, которое редактируется и review публикуется.
- **Lease** — временное владение job/PR worker-ом; истекает и восстанавливается.
- **Sweeper** — очистка stale контейнеров/директорий/lease.

## Приложение Г. Чек-лист утверждения spec

Перед переходом к `decompose` пользователь должен утвердить:

- [ ] MVP-поведение и границы совпадают с утверждённым scope.
- [ ] Q-SP-1…Q-SP-12 resolved; Q-SP-5 принят как «не приоритет MVP».
- [x] D-063…D-075 рассмотрены; все accepted (включая D-065) и зафиксированы в
      decision log (гейт `spec` закрыт 2026-12-02, D-076).
- [ ] Security policy (PAT, prompt injection, output, egress, container)
      приемлема.
- [ ] Acceptance criteria AC-1…AC-26 и тестовый план достаточны.
- [ ] Отложенные возможности (replies, approve/request changes, per-repo
      config, linters) не входят в MVP.
- [ ] Нет automation note (D-061).
- [ ] Нет требований к token caps/model-call caps; findings safety cap — только
      spec-политика.

После утверждения оркестратор обновляет `state.yaml` и `decision-log.md`,
переводит проект в `decompose`.
