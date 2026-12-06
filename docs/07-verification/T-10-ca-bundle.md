# Проверка «operator CA bundle для B» (D-111, D-112, D-113)

Статус: completed
Фаза: `implement` (независимая проверка)
Проверяет: verifier
Дата: 2026-12-03
Проверяемый отчёт: `docs/06-implementation/T-10-ca-bundle.md` (недоверенный источник)
Поручение: `T-10_ca_bundle` (state.yaml `next`)
Связанные решения: D-111 (CA bundle), D-112 (правило секретов), D-113 (host/container пути)
Предыдущий прогон: отменён пользователем; проверка выполнена заново с нуля.

## 1. Что проверялось

Заявленный объём: только `reviewer/` + `docs/06-implementation/T-10-ca-bundle.md`.

1. Разделение `B_CA_CERT_HOST_PATH` (bind source для Docker daemon) и
   `B_CA_CERT_CONTAINER_PATH` (preflight в worker); mount source = host path;
   fail closed для container path без host path; нечитаемый container path →
   `runner_config_invalid`, `RunnerErrorKind.CONFIG`, `retryable=False`, без
   утечки пути/PEM.
2. Отсутствие регрессий без CA: ровно 3 mount и 2 env.
3. Env B: `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` = `B_CA_TARGET`; `b-env.sh` не
   перетирает значения; entrypoint fail closed при недоступном bundle; обычный
   запуск не ломается.
4. Compose: базовый `compose.yaml` без CA не меняется; overlay добавляет только
   worker volume+env; app/poller не получают CA; overlay fail closed без host path.
5. Утечки: PEM/пути в логах, ошибках, тестах; отсутствие PEM и секретов в
   репозитории; `.env` не закоммичен.
6. Тесты: полный прогон с PostgreSQL, targeted, ruff/format/mypy/lock,
   `docker compose config` (base и overlay с dummy path).
7. Скоуп изменений.

Соблюдение D-112: `.env`/`reviewer/.env`/`reviewer/containers/.env` не
открывались и не грепались; live-вызовов к GitHub/Alfagen не делалось; во всех
проверках использованы dummy-значения (`test-only`, `/tmp/dummy-ca.pem`,
`https://alfagen.example.invalid/v1`). Единственное касание сети — описанный в
§9 инцидент с DNS-резолвом dummy-хоста, реальных ключей не было.

## 2. Скоуп и гигиена

- `git status --porcelain`: `M .gitignore`, `M README.md` (T-1), untracked
  `.env.example`, `.opencode/`, `AGENTS.md`, `docs/`, `reviewer/`. Коммитов и
  пушей нет; `git log` — только `b0fd89d Initial commit`.
- Трекается 2 файла; `.pem`/`.key`/`.crt` и `.env` среди tracked нет
  (`git ls-files`).
- `git check-ignore -v reviewer/.env reviewer/containers/.env reviewer/runs` →
  `.gitignore:153` (`.env`) и `.gitignore:228` (`reviewer/runs/`). Локальный
  `reviewer/containers/.env` (0600) существует, но ignored и untracked
  (файл не читался — D-112).
- Скан `reviewer/` на `BEGIN CERTIFICATE`/`PRIVATE KEY`: только dummy-строки в
  `tests/test_runner.py:298`, `tests/test_b_container.py:537` и проверки
  отсутствия PEM в `tests/test_compose.py:258-259`; реальных PEM/ключей нет.
- Вне `reviewer/` в окне этой задачи менялись только
  `docs/00-process/{decision-log.md,state.yaml}` и отчёты
  `docs/06-implementation/T-10-*.md`; `spec`, `decomposition` и план W1 в этом
  окне не менялись. См. §9 о параллельных изменениях.

## 3. Findings

### F-1 — MAJOR — образ `reviewer-b:2.4.2` собран до правок `b-env.sh`/`b-entrypoint.sh`

`reviewer/containers/b-env.sh:30-39`, `reviewer/containers/b-entrypoint.sh:47-61`
(источники) против образа `reviewer-b:2.4.2` (`cab8fb4d81cd`, 2026-12-02 18:13 MSK).

Что не так: изменения `b-env.sh` (00:32) и `b-entrypoint.sh` (00:34) новее
собранного B-образа. В образе:

- `b-env.sh` не содержит re-export'а `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE`
  (md5 внутри образа `6a61a36e…` ≠ репозиторный `c2d4df6a…`);
- entrypoint не содержит CA-guard: `grep -c "CA bundle is not readable"`
  внутри образа → `0`.

Почему это важно: live-прогон T-10 запускает именно `OPENCODE_IMAGE=reviewer-b:2.4.2`,
поэтому заявленное «entrypoint fail closed при недоступном bundle» в реальном
прогоне не выполнится, а `D-109` («canonical build») для B-образа больше не
соответствует содержимому `reviewer/containers/`. Для `reviewer-app:local`
образ актуален: `md5sum /app/app/config.py /app/app/runner.py` совпадает с
рабочим деревом (пересобран 01:31).

Минимальное направление исправления: пересобрать B-образ из
`containers/Dockerfile.b` (`docker build -f containers/Dockerfile.b -t reviewer-b:2.4.2 .`)
до live-прогона и приложить probe (md5/`grep` обоих скриптов внутри образа +
fail-closed прогон entrypoint). Правку отчёта/decision log выполняет
оркестратор.

### F-2 — MINOR — host-путь CA утекает в persisted error, а ошибка классифицируется как retryable

`reviewer/app/runner.py:256-264` (обработка `create_container`), при
`reviewer/app/runner.py:440-457` (preflight).

Что не так: preflight проверяет только `effective_b_ca_cert_container_path`.
Если container path читается, а `B_CA_CERT_HOST_PATH` на хосте отсутствует
(опечатка, файл не смонтирован на хост, другой узел), ошибка приходит из
Docker при create и уходит как
`runner_create_failed` / `RunnerErrorKind.DOCKER` / `retryable=True`.
Воспроизведено на реальном демоне с dummy-путём:

```
APIError: 400 Client Error ... ("invalid mount config for type "bind":
bind source path does not exist: /srv/reviewer/secrets/alfa-ca.pem")
```

`_message`/`sanitize_message` вырезают только userinfo в URL, поэтому
абсолютный host-путь сохраняется в `RunnerResult.error_message` →
`runs.error_message` / `jobs.last_error_message` (`app/worker.py:926,970-975`);
путь в PEM-содержимом не утекает.

Дополнительно: постоянная конфигурационная ошибка трактуется как transient,
то есть на неё расходуются 3 попытки (`MAX_TRANSIENT_RETRIES=2`) и дневной
лимит прогонов, вместо одного детерминированного fail closed. Здесь же
находится тест, закрепляющий это поведение как успешное:
`tests/test_runner.py:329-353` использует несуществующий host-путь
`/srv/reviewer/secrets/alfa-ca.pem` и утверждает `result.ok is True`, то есть
проверяет только worker-видимость и не покрывает ветку «container ок, host нет».

Почему это важно: D-113 и DoD требования «без утечки пути» покрывают только
ветку нечитаемого container path; при этом именно разрыв host/container —
исходная причина D-113. В live это даст «retryable docker error» с host-путём
в БД/логах вместо понятного `runner_config_invalid`, что усложняет triage и
тратит retry-бюджет. Утечка ограничена путём (не PEM и не секрет), поэтому
severity ниже BLOCKER, но требование «пути не в логах/ошибках» не выполнено
для этой ветки.

Минимальное направление исправления: на ошибке create с bind-source
CA-пути возвращать `runner_config_invalid` (`CONFIG`, `retryable=False`) с
сообщением без пути (например «CA bundle bind source is not available on the
host; check B_CA_CERT_HOST_PATH»), либо вырезать абсолютные пути в
`_message`/`_failure` для CA-mount ошибок; добавить тест «container path ок,
host path отсутствует/невалиден» на уровне маппинга ошибки. Проверка
существования host-пути из worker'а принципиально невозможна (её делает
демон) — это остаётся ограничением, но классификация и сообщение должны быть
корректны.

### F-3 — MINOR — контракт spec §14/§9.2 не обновлён под новые переменные и mount

`docs/04-spec/spec.md:1275-1325` (§14, таблица переменных), `:913-920` (§9.2,
таблица монтирований B).

Что не так: `B_CA_CERT_HOST_PATH` и `B_CA_CERT_CONTAINER_PATH` — новые
runtime-переменные worker'а, задающие четвёртый read-only mount B
(`/opt/reviewer/ca/ca.pem`) и TLS-env B. Ни в закрытой таблице §14, ни в
таблице монтирований §9.2 они не появились; `docs/06-implementation/T-10-ca-bundle.md:28-29`
прямо выводит правку spec из объёма. `grep B_CA_CERT docs/04-spec/spec.md` —
пусто.

Почему это важно: spec — утверждённый источник истины, а §14 объявлен
контрактом конфигурации (`reviewer/app/config.py:3`). Расхождение кода и
утверждённого контракта нарушает матрицу AGENTS.md §6.1 («изменение поведения/
контракта → документ обновляется в той же задаче»). Пробел не новый: в §14
также отсутствуют `RUN_ROOT_HOST_PATH`/`REVIEWER_CONFIG_HOST_PATH` из T-9,
то есть D-111/D-113 расширяют уже существующий долг.

Минимальное направление исправления: planner'у добавить в §14 обе переменные
(секрет — нет, назначение — bind source / preflight) и в §9.2 — условный
четвёртый mount `/opt/reviewer/ca/ca.pem` (`read-only`, optional), плюс
отметку о TLS-env B; заодно закрыть долг T-9. Код при этом не меняется.

### F-4 — NIT — сообщение preflight вводит в заблуждение, когда container path не задан

`reviewer/app/runner.py:446-453`.

Что не так: при заданном только `B_CA_CERT_HOST_PATH` (без overlay)
`effective_b_ca_cert_container_path` = host path, и при недоступности файла
в worker возвращается «B_CA_CERT_CONTAINER_PATH must point to a readable PEM
file inside the worker», хотя оператор эту переменную не задавал.

Почему это важно: это ровно тот сценарий, который оператор увидит при запуске
базового `compose.yaml` с CA в env (забыл overlay); сообщение указывает не на
ту переменную и не подсказывает про `compose.ca.yaml`.

Минимальное направление исправления: при `b_ca_cert_container_path is None`
использовать отдельный текст (например «CA bundle is not visible inside the
worker; use containers/compose.ca.yaml or set B_CA_CERT_CONTAINER_PATH»).

### F-5 — NIT — `.DS_Store` не в `.gitignore`

`.DS_Store`, `reviewer/.DS_Store` (untracked).

Что не так: оба файла видны в `git status` и не игнорируются
(`git check-ignore` → rc=1). К этой задаче отношения не имеют (появились
раньше), но при `git add -A` попадут в коммит.

Минимальное направление исправления: добавить `.DS_Store` в корневой
`.gitignore` (отдельным решением оркестратора, вне CA-скоупа).

## 4. Подтверждённые требования (evidence)

### 4.1. Host/container пути и fail closed

- `app/config.py:138-144` — `b_ca_cert_host_path`, `b_ca_cert_container_path`,
  оба пустые/whitespace → `None` через `_empty_secret_is_unset`
  (`:161-176`); `:192-202` — `container paths must be absolute`;
  `:342-356` — `effective_b_ca_cert_container_path` (container → host → `None`).
  Загрузка настроек файловую систему не трогает (подтверждено
  `tests/test_config.py:323-332`).
- `app/runner.py:440-454` — preflight по container path; ошибка
  `runner_config_invalid`, `RunnerErrorKind.CONFIG`, `retryable=False`,
  сообщение без пути и PEM.
- `app/runner.py:458-469` — container path без host path → fail closed.
- `app/runner.py:489-497` — mount source = `b_ca_cert_host_path`,
  target = `B_CA_TARGET` (`:68`), `read_only=True`; env
  `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` = `B_CA_TARGET`.
- Тесты: `tests/test_runner.py:329-353`, `:356-381` (путь и `absent.pem` не в
  сообщении, `fake.created == 0`, `image_calls == []`), `:383-403`, `:447-460`
  (каталог вместо файла), `:462-480` (mode 000, path не в сообщении),
  `tests/test_config.py:339-378`.
- Docker probe на реальном образе: bind `dummy-ca.pem` →
  `/opt/reviewer/ca/ca.pem:ro` при `--read-only` и `--user 10001:10001`
  доступен (isfile/readable/open-ok); в B-образе (`10002`) файл читается,
  даже если `/opt/reviewer/ca` в образе нет (bind создаёт точку).

### 4.2. Без CA — регрессий нет

- `app/runner.py:480-488` — ровно три mount; env остаётся двумя.
- `tests/test_runner.py:405-424` — `len(spec.mounts) == 3`, env ровно
  `ALFAGEN_BASE_URL`/`ALFAGEN_API_KEY`.
- `docker compose config` (base, dummy env): worker ровно 3 volume
  (`runs`, `agent`, `docker.sock`), `B_CA_CERT_CONTAINER_PATH` отсутствует,
  `B_CA_CERT_HOST_PATH: ""`.

### 4.3. Env в B и b-env.sh / entrypoint

- `containers/b-env.sh:30-39` — значения только re-export'ятся, не
  присваиваются; `tests/test_b_container.py:415-433` (не перетирает),
  `:436-464` (без CA переменные не появляются).
- `containers/b-entrypoint.sh:52-61` — fail closed при заданной переменной и
  недоступном файле, без печати пути/PEM; тесты `tests/test_b_container.py:511-527`,
  `:556-579`, `:583-600`, `:603-622`.
- Прогон на реальном образе `reviewer-b:2.4.2` с примонтированными
  репозиторными скриптами, dummy CA и fake `opencode`:
  - CA доступен → `NODE=/opt/reviewer/ca/ca.pem SSL=/opt/reviewer/ca/ca.pem`,
    команда ровно `run --standalone --format json --agent review-orchestrator
    --model alfagen/VIP-EVC-DeepSeek-V4.1-Flash --auto review`, rc=0;
  - CA не задан → `NODE= SSL=`, rc=0 (обычный запуск не ломается);
  - `NODE_EXTRA_CA_CERTS` задан, файла нет → `refusing to start B:
    NODE_EXTRA_CA_CERTS is set but the CA bundle is not readable`, rc=1,
    путь не напечатан.
  Ограничение: это проверка скриптов репозитория, не содержимого собранного
  образа (см. F-1).

### 4.4. Compose

- `containers/compose.yaml:78-81` — `B_CA_CERT_HOST_PATH` уже был в worker
  (default пусто); базовый файл в этом окне не менялся (`compose.yaml` mtime
  00:18, overlay 00:56).
- `containers/compose.ca.yaml:26-31` — только `services.worker`, volume
  `${B_CA_CERT_HOST_PATH:?…}:${B_CA_CERT_CONTAINER_PATH:-/opt/reviewer/ca/ca.pem}:ro`
  и env `B_CA_CERT_CONTAINER_PATH`; секретов/PEM нет.
- `docker compose config` (base vs overlay, dummy
  `B_CA_CERT_HOST_PATH=/tmp/dummy-ca.pem`): `app`, `poller`, `postgres`,
  `migrate` — побайтово идентичны; `worker` +1 env
  (`B_CA_CERT_CONTAINER_PATH=/opt/reviewer/ca/ca.pem`) и +1 volume
  (`source=/tmp/dummy-ca.pem`, `target=/opt/reviewer/ca/ca.pem`,
  `read_only=true`); top-level volumes без изменений (`postgres-data`).
- Fail closed: без переменной и с пустой переменной → rc=1,
  `required variable B_CA_CERT_HOST_PATH is missing a value: …`.
- Переопределение `B_CA_CERT_CONTAINER_PATH` работает согласованно:
  `B_CA_CERT_CONTAINER_PATH=/opt/elsewhere/ca.pem` → и volume target, и env
  указывают на этот путь (рассинхрона нет).
- `tests/test_compose.py:227-297` — static + реальный config + fail closed;
  `tests/test_b_container.py:605-618` — CA-ключи отсутствуют у app/poller,
  `B_CA_CERT_CONTAINER_PATH` не появляется в базовом compose.
- `tests/test_docker_client.py:242-271` — 4-й mount маппится в SDK как
  `Type=bind`, `ReadOnly=True`, env проходит.

### 4.5. Утечки

- `RunnerResult.error_message` для CA-веток preflight (`:451-452`, `:467`) не
  содержит пути/PEM; тесты утверждают отсутствие `str(path)` и `absent.pem`.
- PEM-содержимое не попадает ни в `spec.command`, ни в `spec.environment`
  (`tests/test_runner.py:325-326`).
- В репозитории нет PEM/приватных ключей и .env (см. §2). Остаточный риск —
  см. F-2 (host-путь в create-ошибке).

## 5. Тесты и quality gates

Рабочий каталог — `reviewer/`, PostgreSQL на `127.0.0.1:55433`
(`reviewer-test-postgres-1`, healthy, контейнер не трогался).

| Команда | Результат |
|---|---|
| `TEST_DATABASE_URL=… uv run pytest -q` (первый прогон) | `899 passed, 1 warning in 47.21s` |
| targeted `test_config/test_runner/test_compose/test_b_container/test_docker_client` | `229 passed in 4.94s` |
| targeted + `test_no_secrets` | `233 passed in 4.92s` |
| `env -u TEST_DATABASE_URL uv run pytest -q` | `738 passed, 165 skipped` (skipped — DB-тесты, не считаются зелёными) |
| `uv run ruff check .` | `All checks passed!` (на исходном срезе) |
| `uv run ruff format --check .` | `76 files already formatted` (на исходном срезе) |
| `uv run mypy app tests` | `Success: no issues found in 66 source files` (на исходном срезе) |
| `uv lock --check` | `Resolved 44 packages in 3ms` |
| `docker compose -f containers/compose.yaml config` (+dummy env) | rc=0 |
| `… -f containers/compose.yaml -f containers/compose.ca.yaml config` (`B_CA_CERT_HOST_PATH=/tmp/dummy-ca.pem`) | rc=0, worker-only volume+env |
| overlay без/с пустым `B_CA_CERT_HOST_PATH` | rc=1, явная ошибка интерполяции |

Замечание по гигиене тестов: compose-тесты вызывают `docker compose` без
`--env-file`, поэтому Compose подхватывает локальный `containers/.env`. Это не
ломает новые CA-тесты (они сравнивают base и overlay в одинаковом окружении, а
`test_ca_override_requires_host_ca_path` перекрывает переменную пустым shell-
значением → rc=1), но означает, что «герметичность» держится на autouse-fixture
`tests/conftest.py:24-27`, а не на изоляции от `containers/.env`. Наблюдение,
не finding.

## 6. Регрессии

- Полный прогон с PostgreSQL на исходном срезе задачи (899) был зелёным, включая
  webhook/poller/queue/checkout/worker/executor/runner/validator/publisher/
  output safety/sweeper.
- CA-изменения локализованы в `config.py`/`runner.py`, overlay и тестах; без CA
  путь исполнения не меняется (§4.2).
- `tests/test_no_secrets.py` и `tests/test_imports.py` — в зелёном targeted.
- `tests/test_checkout.py` (не входит в CA-скоуп) на исходном срезе был зелёным;
  см. §9 про последующие изменения.

## 7. Ограничения проверки

- **Дерево менялось параллельно во время проверки другим поручением**
  (`T-10_safe_directory`, затем `T-10` entrypoints): после 01:42 появились
  `app/checkout.py`, `README.md`, `tests/test_checkout.py`, затем в 02:02-02:04
  — `app/worker_entry.py`, `app/poller_entry.py`, `tests/test_entrypoints.py`,
  правки `app/worker.py`/`poller.py`/`queue.py`/`webhook*.py`/
  `containers/compose.yaml`/`tests/test_compose.py`. Поэтому:
  - полный прогон в 02:06 дал `3 failed, 911 passed` — падения только в
    `tests/test_entrypoints.py` (новое, чужое поручение), к CA-изменению не
    относятся;
  - `ruff check .`/`ruff format --check .`/`mypy app tests` в 02:08 красные
    из-за `tests/test_entrypoints.py` и `tests/test_compose.py` (чужой diff);
  - на CA-скоупе всё зелёное: `ruff check app/config.py app/runner.py
    tests/test_config.py tests/test_runner.py tests/test_b_container.py` →
    `All checks passed!`; `ruff format --check` тех же файлов → 5 файлов;
    `mypy app/config.py app/runner.py` → `Success`; CA-targeted прогон на
    актуальном дереве → `230 passed`.
  Итоговые цифры §5 относятся к срезу до появления файлов чужого поручения;
  drift зафиксирован по md5 (`NO DRIFT` для CA-файлов между прогонами).
- Live B → Alfagen с реальным PEM и реальными ключами не выполнялся (D-112):
  live smoke — за оркестратором. Поэтому фактическое доверие внутреннему CA
  подтверждено только структурно (mount+env) и на dummy-PEM.
- Полный Compose-стек с CA не поднимался: worker не перезапускался, overlay
  проверен `docker compose config` и локальными docker-probe. Существующий
  стек `reviewer-live-*` и `reviewer-test-postgres-1` не изменялись.
- Canonical build B-образа не пересобирался (см. F-1): образ оказался старее
  правок, что и стало находкой.
- Инцидент в ходе probe: попытка прогнать **старый** entrypoint внутри
  `reviewer-b:2.4.2` привела к тому, что `opencode` повторял `retry` к
  `alfagen.example.invalid` (dummy-хост, dummy-ключ `test-only`); запросов с
  реальными ключами не было, DNS вернул `ENOTFOUND`, контейнер остановлен
  вручную (`docker rm -f`). Bleed-эффекта нет; на вывод о F-1 это и указало.

## 8. Q-T10-CA и остаточные допущения

| ID | Классификация | Комментарий |
|---|---|---|
| Q-T10CA-1 | `LIMIT` | Live TLS к внутреннему CA не проверялся (D-112): нет реального PEM и ключа. |
| Q-T10CA-2 | `assumption` | `SSL_CERT_FILE` у OpenSSL-клиентов **заменяет** bundle; в README (TLS-раздел) это оговорено, для Node/OpenCode достаточно `NODE_EXTRA_CA_CERTS`. Если в B появится non-Node TLS-клиент, оператор должен собрать combined bundle. |
| Q-T10CA-3 | `risk` | Проверка существования host-пути из worker'а невозможна; гарантия «fail closed до создания B» действует только для container path. См. F-2. |
| Q-T10CA-4 | `assumption` | Default `B_CA_CERT_CONTAINER_PATH=/opt/reviewer/ca/ca.pem` в overlay совпадает с `B_CA_TARGET`, но это разные namespace (worker vs B); путаницы не создаёт, т.к. mount source — host path. Подтверждено config-диффом. |
| Q-T10CA-5 | `LIMIT` | `docker compose config` в тестах требует установленный Compose; без него тесты skip (существующий паттерн `_require_docker_compose`). В этой проверке Compose v5.4.0 присутствовал. |

## 9. Вердикт

`NEEDS_WORK`

CA-механика реализована корректно и соответствует D-111/D-113 в проверенном
объёме: разделение host/container путей, mount source = host path, preflight по
container path, fail closed для container-без-host и нечитаемого container path
(`runner_config_invalid`/`CONFIG`/`retryable=False`, без пути), отсутствие
регрессий без CA (3 mount / 2 env), `b-env.sh` не перетирает TLS-переменные,
entrypoint fail closed, overlay трогает только worker и падает без host path,
секретов и PEM в репозитории нет. На исходном срезе зелёные 899 тестов с
PostgreSQL, ruff/format/mypy/lock и `docker compose config` (base и overlay).

Блокирует приёмку: F-1 (MAJOR) — canonical B-образ старее правок, поэтому
заявленный entrypoint-guard в live-прогоне отсутствует и evidence D-109 для B
недействителен. Требует исправления/фиксации: F-2 (MINOR) — host-путь CA
утекает в persisted error и ошибка классифицируется как retryable; F-3 (MINOR)
— spec §14/§9.2 не отражают новые переменные и mount (действие planner'а).
F-4/F-5 — NIT.

## 10. Следующий шаг

1. Implementer: закрыть F-2 (классификация и redaction ошибки create для
   CA-mount + тест «container ок, host нет»); пересобрать `reviewer-b:2.4.2` и
   приложить probe содержимого скриптов и fail-closed прогон (F-1).
2. Planner: закрыть F-3 — §14 (обе переменные) и §9.2 (опциональный четвёртый
   mount) в `docs/04-spec/spec.md`, заодно T-9 host-пути.
3. Оркестратор: зафиксировать вердикт в state/decision log и плане W1;
   выполнить live smoke с реальным PEM (D-112 — только оркестратор) и
   приложить evidence доверия внутреннему CA.
4. Повторная проверка verifier после F-1…F-3 на стабильном дереве
   (без параллельных поручений), чтобы цифры полного прогона были воспроизводимы.
