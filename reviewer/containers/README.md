# reviewer/containers — Docker и Compose

Dockerfile и Compose-конфигурация C/B/PostgreSQL (spec §10.1, §14.1; D-073).
В T-2 созданы C app, PostgreSQL 16 и one-shot migrate; в T-5 добавлен
B-образ и конфиг агента; в T-6 — runner, который запускает B ephemeral
(Docker API/SDK) и удаляет контейнер после run. B не является долгоживущим
сервисом.

## Файлы

| Файл | Назначение |
|---|---|
| `Dockerfile` | C app: Python 3.13, uv, git/ca-certificates, non-root, runtime-зависимости |
| `Dockerfile.b` | B: официальный OpenCode 2.4.2 по digest, non-root, read-only rootfs, entrypoint `opencode run` |
| `b-entrypoint.sh` | fail-closed проверки env и запуск `opencode run --standalone --format json` |
| `b-env.sh` | фиксирует `HOME`, `OPENCODE_CONFIG_DIR`, `OPENCODE_DISABLE_*`, `OPENCODE_DB` до запуска OpenCode |
| `compose.yaml` | `postgres`, `migrate`, `app`, `worker`, `poller`; healthchecks; без публикации БД; B не сервис |
| `compose.test.yaml` | test-overlay: PostgreSQL на loopback для pytest |
| `.env.example` | шаблон `containers/.env` без секретов |

## Запуск

```sh
cd reviewer
cp containers/.env.example containers/.env
# POSTGRES_PASSWORD обязателен, URL-safe (например `openssl rand -hex 16`)
# Host run-root для B bind mounts: создайте до `up` и дайте worker uid 10001
# право записи (Linux).
mkdir -p runs
sudo chown -R 10001:10001 runs
# DOCKER_GID: Linux stat -c '%g' /var/run/docker.sock; macOS Docker Desktop
# обычно требует fallback 0 (root-group, риск). Можно задать в containers/.env.
export DOCKER_GID=0
# Абсолютные host paths (если не заданы, Compose берёт $PWD/runs и $PWD/agent):
export RUN_ROOT_HOST_PATH="$PWD/runs"
export REVIEWER_CONFIG_HOST_PATH="$PWD/agent"
docker compose -f containers/compose.yaml up -d --build
docker compose -f containers/compose.yaml ps
curl -fsS http://127.0.0.1:8000/readyz
docker compose -f containers/compose.yaml logs --no-log-prefix worker
```

`containers/.env` gitignored. Compose читает его как project env file и
интерполирует значения в `environment` сервисов. Без `POSTGRES_PASSWORD`
`docker compose config`/`up` завершаются ошибкой, а не запускают БД со слабым
default-паролем.

## Сервисы

| Сервис | Образ | Порт | Роль |
|---|---|---|---|
| `postgres` | `postgres:16-alpine` + digest | нет | durable state (spec §10) |
| `migrate` | C app image | нет | `alembic upgrade head`, завершается |
| `app` | C app image | `127.0.0.1:${APP_PORT:-8000}` | FastAPI health/ready и webhook (T-2/T-3); без Docker socket |
| `worker` | C app image | нет | `python -m app.worker_entry`: claim/lease, checkout, `ReviewExecutor` (T-4/T-9); Docker socket + B env |
| `poller` | C app image | нет | `python -m app.poller_entry`: polling reconciliation (T-11); только read GitHub + очередь, без Docker socket/B env |

`b` намеренно **не** является сервисом Compose: на каждый run
`app.runner.OpenCodeRunner` (T-6) создаёт отдельный ephemeral-контейнер через
Docker API и удаляет его после run. Ниже приведён reference `docker run` для
ручной проверки.

Порядок: `postgres` healthy → `migrate` completed successfully → `app`, `worker`
и `poller`. `app` healthcheck вызывает `/readyz`; `worker` healthcheck проверяет
доступность PostgreSQL, запись в host-bound run-root и Docker socket, а
`restart: unless-stopped` перезапускает процесс при падении. `poller`
healthcheck проверяет только PostgreSQL; Docker socket у него отсутствует.

`worker` и `poller` запускаются через `python -m app.worker_entry` /
`python -m app.poller_entry`. Пакетные модули нельзя запускать как
`python -m app.worker`/`-m app.poller`: это создаёт второй экземпляр модуля и
ломает persisted-поля run (D-116).

`postgres` использует named volume `postgres-data`. Run-root C worker —
**host bind** (`RUN_ROOT_HOST_PATH` → `/var/lib/reviewer/runs`), не named
volume: Docker daemon разрешает bind source B на host (F-1). Config worker —
host bind `REVIEWER_CONFIG_HOST_PATH` (обычно абсолютный `reviewer/agent`) →
`/opt/reviewer/config`. Порт PostgreSQL в базовом файле не публикуется.
`compose.test.yaml` добавляет loopback-публикацию `127.0.0.1:55432` только для
интеграционных тестов.

Секреты по процессам:

| Переменная | app (API) | worker | poller |
|---|---|---|---|
| `DATABASE_URL` | да | да | да |
| `GITHUB_PAT` | да (webhook process) | да (checkout/publish) | да (только GET) |
| `GITHUB_WEBHOOK_SECRET` | да | нет | нет |
| `PROVIDER_NAME` / `PROVIDER_MODEL` / `PROVIDER_BASE_URL` / `PROVIDER_API_KEY` | нет | да (передаёт в B) | нет |
| `OPENCODE_*`, `B_*` | нет | да | нет |
| `RUN_ROOT_HOST_PATH`, `REVIEWER_CONFIG_HOST_PATH`, `B_CA_CERT_HOST_PATH`, `B_CA_CERT_CONTAINER_PATH` | нет | да (host bind / preflight) | нет |
| Docker socket + `DOCKER_GID` | нет | да (D-079/F-2) | нет |

B получает только `PROVIDER_NAME`/`PROVIDER_MODEL`/`PROVIDER_BASE_URL`/
`PROVIDER_API_KEY` (плюс TLS-переменные при заданном внутреннем CA); PAT,
`DATABASE_URL`, webhook secret и устаревшие `ALFAGEN_*` в B не попадают
(последнее — fail closed в entrypoint). `PROVIDER_API_KEY` есть у worker-а,
чтобы инжектировать его в B, и не пишется в логи C.

## Переменные

- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` — учётные данные БД;
  пароль обязателен и должен быть URL-safe, потому что Compose собирает
  `DATABASE_URL` для app/migrate.
- `APP_PORT` — loopback-порт API (default `8000`).
- `TEST_POSTGRES_PORT` — loopback-порт БД в test-overlay (default `55432`).
- `RUN_ROOT_HOST_PATH` — абсолютный host-каталог, bind в worker
  `/var/lib/reviewer/runs` и источник B bind mounts; default при запуске из
  `reviewer/` — `$PWD/runs`. Каталог должен быть writable для uid/gid 10001
  (Linux: `mkdir -p runs && chown -R 10001:10001 runs`).
- `REVIEWER_CONFIG_HOST_PATH` — абсолютный host-путь продуктового config
  (обычно `reviewer/agent`), bind в worker `/opt/reviewer/config` и источник B
  mount; default — `$PWD/agent`.
- `B_CA_CERT_HOST_PATH` — optional, абсолютный **host**-путь к PEM-файлу с
  внутренним CA (D-111), bind source для B. Runner монтирует его read-only в B
  как `/opt/reviewer/ca/ca.pem` и выставляет
  `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE`. Пустое значение = B доверяет только
  публичным root CA. Файл не коммитится; нечитаемый/отсутствующий файл →
  fail closed `runner_config_invalid`.
- `B_CA_CERT_CONTAINER_PATH` — optional, путь того же PEM **внутри worker**,
  который проверяет preflight; в Compose его задаёт
  `containers/compose.ca.yaml` (default `/opt/reviewer/ca/ca.pem`). Пустое
  значение = `B_CA_CERT_HOST_PATH` (локальный запуск).
- `DOCKER_GID` — GID Docker socket для `group_add` worker-а (F-2). Linux:
  `stat -c '%g' /var/run/docker.sock`; macOS Docker Desktop обычно remap-ит
  socket в root:root, поэтому используйте fallback `0` (root-group, риск).
  Проверка: `docker exec reviewer-worker-1 python -c "import os;
  print(os.access('/var/run/docker.sock', os.W_OK))"`.
- `SWEEPER_INTERVAL_SECONDS` — интервал периодического sweeper-а worker-а
  (D-132); default `300`, минимум `30`. Startup recovery выполняется один раз
  при старте независимо от него; удаляются stale run-каталоги (24 ч) и stale
  B-контейнеры label `reviewer-run`, не принадлежащие активным run.
- Очистка host run-root: worker удаляет per-run подкаталоги после terminal;
  пустой `runs/` остаётся. Удалять содержимое вручную только при остановленном
  worker: `rm -rf "$RUN_ROOT_HOST_PATH"/*`.
- `POSTGRES_IMAGE`, `APP_IMAGE` — необязательные override-ы для offline/mirror
  окружений; defaults в `compose.yaml` запинены по digest/tag. Менять их стоит
  только если registry недоступен.
- Остальные C-переменные spec §14 можно добавить в `containers/.env`; Compose
  прокидывает их в `app`/`worker`/`poller` через явные `environment` списки.
- `ALLOWLIST_REPOS` — exact lower-case full `owner/name`. Compose default и
  `containers/.env.example` используют `borissmorodin/yandex-takehome`; bare
  имя (spec default `yandex-takehome`) никогда не матчится с полным именем,
  поэтому для другого репозитория укажите свой `owner/name`.
- `PROCESSING_ENABLED` — общий kill switch C (spec §4.7): `false` оставляет
  `poller` idle без GitHub-запросов и jobs и не двигает курсоры.
  `POLL_INTERVAL_SECONDS`, `POLL_JITTER_SECONDS`,
  `POLL_BOOTSTRAP_WINDOW_MINUTES`, `POLL_MAX_PRS_PER_REPO` передаются в
  `poller` из общего C env. Отдельного `POLLING_ENABLED` нет.

B-переменные (`PROVIDER_NAME`, `PROVIDER_MODEL`, `PROVIDER_BASE_URL`,
`PROVIDER_API_KEY`, `OPENCODE_IMAGE`, `OPENCODE_*`, `B_PROVIDER_NETWORK`,
`B_CPU_LIMIT`, `B_MEMORY_LIMIT`, `B_PIDS_LIMIT`, `B_TMPFS_SIZE`,
`B_TIMEOUT_SECONDS`) получает только сервис `worker` (T-9), чтобы запустить
ephemeral B (T-6). API их не видит. `PROVIDER_BASE_URL` и `PROVIDER_API_KEY` в
`.env.example` пустые: реальные значения задаются локально или в secret store;
внутренний URL в репозиторий не добавляется.

## B: ephemeral review container (T-5/T-6)

B запускается на один run: `app.runner.OpenCodeRunner` создаёт контейнер с
уникальным именем `reviewer-b-<run_id>`, метками `reviewer-run=<run_id>` и
`reviewer-pr=<owner/repo>#<N>`, читает JSONL из stdout и удаляет контейнер в
`finally`. B не является сервисом и не имеет GitHub-доступа, Docker socket,
host FS, PAT, `DATABASE_URL` или webhook secret.

Сборка (context — `reviewer/`, как у C-образа; конфиг агента не копируется и
монтируется на run). Default `OPENCODE_IMAGE=reviewer-b:2.4.2`; для локальной
сборки можно явно использовать `reviewer-b:local`:

```sh
cd reviewer
docker build -f containers/Dockerfile.b -t reviewer-b:2.4.2 .
```

Reference-запуск (пути run-root подставьте свои):

```sh
RUN_ID="$(uuidgen | tr '[:upper:]' '[:lower:]')"
RUN_ROOT="${RUN_ROOT:-$PWD/runs}"

# B is not a Compose service. The runner (`app.docker_client.ensure_network`)
# creates its dedicated bridge network if missing (D-162: egress is not
# restricted, `--internal` is NOT required). B is attached only to this network,
# so the C control network (app/PostgreSQL) is not reachable. Create it once for
# a manual run; a pre-existing network is reused.
docker network create reviewer-provider 2>/dev/null || true

docker run --rm \
  --name "reviewer-b-$RUN_ID" \
  --label "reviewer-run=$RUN_ID" \
  --user 10002:10002 \
  --read-only \
  --tmpfs /tmp:rw,size=512m,mode=1777 \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --pids-limit 256 \
  --memory 2g \
  --cpus 2 \
  --network reviewer-provider \
  -v "$RUN_ROOT/$RUN_ID/repo:/workspace/repo:ro" \
  -v "$RUN_ROOT/$RUN_ID/input:/workspace/input:ro" \
  -v "$PWD/agent:/opt/reviewer/config:ro" \
  -e PROVIDER_NAME \
  -e PROVIDER_MODEL \
  -e PROVIDER_BASE_URL \
  -e PROVIDER_API_KEY \
  reviewer-b:2.4.2 \
  "Review the pull request described in /workspace/input/task.json."
```

Обязательные свойства:

- **Монтирования:** `repo`, `input`, `config` — read-only; при заданном
  `B_CA_CERT_HOST_PATH` добавляется четвёртый read-only mount `ca.pem`
  (source — host path, preflight проверяет container path); `/tmp` — tmpfs с
  ограничением (default `512m`); корневая ФС read-only.
- **Секреты:** только `PROVIDER_NAME`/`PROVIDER_MODEL`/`PROVIDER_BASE_URL`/
  `PROVIDER_API_KEY` в env (плюс `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` при
  заданном CA). Entrypoint отказывается стартовать, если выставлены
  `GITHUB_PAT`, `GITHUB_TOKEN`, `GH_TOKEN`, `DATABASE_URL`,
  `GITHUB_WEBHOOK_SECRET`, устаревшие `ALFAGEN_BASE_URL`/`ALFAGEN_API_KEY`,
  `OPENCODE_CONFIG` или `OPENCODE_CONFIG_CONTENT`, а также если объявленный
  CA-файл не читается.
- **Фиксированная изоляция:** `b-env.sh` принудительно выставляет
  `HOME=/tmp/home`, `OPENCODE_CONFIG_DIR=/opt/reviewer/config`,
  `OPENCODE_DISABLE_PROJECT_CONFIG=1`, `OPENCODE_DISABLE_CLAUDE_CODE=1`,
  `OPENCODE_DB=/tmp/opencode/opencode.db`; значения из `docker run -e` не
  могут это ослабить.
- **Сеть (D-162):** B подключается только к dedicated bridge-сети
  `reviewer-provider`, не к default control network (app/PostgreSQL). Сеть
  создаётся deployment-ом или T-6 (`ensure_network`) как обычная **bridge**-сеть
  (без `--internal`): control-network недоступна, но egress наружу **не**
  ограничивается. Остаточный риск (компрометация рантайма B + exfiltration)
  принят в D-162 и компенсируется отсутствием сетевых инструментов у B и
  pinned-дайджестом образа. Тесты детерминированно проверяют, что сеть
  создаётся как bridge и `internal` не требуется; `manual`-probe на реальном
  демоне подтверждает изоляцию от control-network.
- **Ресурсы:** pids 256, memory 2 GB, CPU 2, tmpfs 512 MB (spec §11.2).
- **Версия:** официальный `ghcr.io/anomalyco/opencode:2.4.2` запинен по
  multi-arch index digest
  `sha256:04c029de93349712b64cc7da6c8400b9ab3e03ca068b98cfe0df11688ba51a30`.
- **Конфиг:** `opencode.jsonc`, агент `review-orchestrator` и skill
  `review-output` берутся из `reviewer/agent` (spec §14.1); project
  `.opencode`, `AGENTS.md`, global config и `.claude` отключены env
  `OPENCODE_DISABLE_PROJECT_CONFIG=1`/`OPENCODE_DISABLE_CLAUDE_CODE=1` и пустым
  `HOME`. Эти значения задаёт `b-env.sh`, а не вызывающая сторона.
- **Canonical build:** если registry недоступен, build не считается
  проверенным (аналогично Q-T2-1); static-тесты и `debug config`/`debug
  agents` на хосте остаются evidence.

### Внутренний CA и TLS (D-111)

`alfagen.moscow.alfaintra.net` использует внутренний CA Alfa-Bank, которого нет
в публичном trust store Alpine-образа B. Без дополнительного PEM запрос B к
провайдеру падает: `certificate verify failed`.

Оператор задаёт два пути к одному PEM-файлу:

- `B_CA_CERT_HOST_PATH` — **абсолютный host-путь** к PEM-файлу с внутренним CA
  (файл лежит вне репозитория и не коммитится); это bind source, который
  разрешает Docker daemon на host;
- `B_CA_CERT_CONTAINER_PATH` — путь того же файла **внутри worker-контейнера**
  (default `/opt/reviewer/ca/ca.pem`); его проверяет preflight.

Runner:

- проверяет в preflight (в процессе worker) container path: путь существует,
  это файл и он читается; иначе fail closed `runner_config_invalid` до создания
  B, без пути/содержимого в сообщении;
- монтирует файл read-only в B из host-пути в `/opt/reviewer/ca/ca.pem`;
- выставляет B `NODE_EXTRA_CA_CERTS=/opt/reviewer/ca/ca.pem` и
  `SSL_CERT_FILE=/opt/reviewer/ca/ca.pem`.

Без переменных у B остаются публичные root CA и прежние три mount / два env.

Получить PEM:

```sh
# macOS: экспорт сертификата из системного keychain
security find-certificate -a -c "Alfa-Bank" -p \
  /Library/Keychains/System.keychain > ~/secrets/alfa-ca.pem

# Linux: взять системный bundle после update-ca-certificates или файл от ИБ
cp /path/from/security/alfa-ca.pem ~/secrets/alfa-ca.pem

# uid 10001 в worker должен читать файл; приватный ключ не нужен
chmod 0644 ~/secrets/alfa-ca.pem
```

Указать host-путь и запустить Compose с CA-override:

```sh
export B_CA_CERT_HOST_PATH="$HOME/secrets/alfa-ca.pem"   # в env или containers/.env
docker compose -f containers/compose.yaml -f containers/compose.ca.yaml up -d
```

`containers/compose.ca.yaml`:

- добавляет worker-у read-only volume
  `${B_CA_CERT_HOST_PATH}:${B_CA_CERT_CONTAINER_PATH:-/opt/reviewer/ca/ca.pem}`;
- выставляет worker-у `B_CA_CERT_CONTAINER_PATH`
  (default `/opt/reviewer/ca/ca.pem`);
- не меняет `app`/`poller`/`postgres` и базовый `compose.yaml`; запуск без
  override остаётся прежним.

Reference `docker run` с CA (добавляются mount и env):

```sh
  -v "$B_CA_CERT_HOST_PATH:/opt/reviewer/ca/ca.pem:ro" \
  -e NODE_EXTRA_CA_CERTS=/opt/reviewer/ca/ca.pem \
  -e SSL_CERT_FILE=/opt/reviewer/ca/ca.pem \
```

Entrypoint B дополнительно fail-closed, если `NODE_EXTRA_CA_CERTS`/
`SSL_CERT_FILE` заданы, а файл отсутствует или не читается; содержимое PEM не
печатается.

Почему путей два: preflight выполняется в процессе worker, а bind source
разрешает Docker daemon на host. Без CA-override worker видит только
`RUN_ROOT`, config и Docker socket, поэтому host-путь внутри него не читается и
live-прогон упал бы с `runner_config_invalid`. `compose.ca.yaml` закрывает этот
разрыв: preflight читает container path, а B получает host path как source.
`containers/.env.example` не копирует PEM в репозиторий.

`NODE_EXTRA_CA_CERTS` дополняет встроенные корни Node, а `SSL_CERT_FILE` для
OpenSSL-клиентов заменяет стандартный bundle. Если внутренний PEM содержит
только CA Alfa-Bank, соберите bundle «публичные корни + внутренний CA», чтобы
не сломать TLS к публичным endpoint-ам.

### Runner (T-6)

`app.runner` реализует контракт §7 без финального pipeline:

- проверяет, что `OPENCODE_IMAGE` присутствует локально; отсутствие — fail
  closed `runner_image_missing`, без implicit pull;
- проверяет продуктовый config (`OPENCODE_CONFIG_DIR/opencode.jsonc`), `repo`/
  `input` и все четыре input-файла (`task.json`, `pr.json`, `diff.patch`,
  `comments.json`) до создания контейнера;
- создаёт обычную dedicated bridge-сеть `B_PROVIDER_NETWORK` (D-162: egress не
  ограничен, `internal` не требуется); default bridge, `host`, `none` и Compose
  `*_default` отклоняются конфигом; control-network B недоступна;
- удаляет stale-контейнеры с тем же label `reviewer-run` перед созданием;
- передаёт только env `PROVIDER_NAME`/`PROVIDER_MODEL`/`PROVIDER_BASE_URL`/
  `PROVIDER_API_KEY` (плюс `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` при заданном
  `B_CA_CERT_HOST_PATH`) и
  `use_config_proxy=False`, поэтому proxy-переменные из `DOCKER_CONFIG` не
  попадают в B; статический prompt не содержит title/body/diff PR;
- ограничивает B `B_TIMEOUT_SECONDS` (default 3300); override и
  `RUN_TIMEOUT_SECONDS` не могут продлить B дольше 3300; принимает
  абсолютный `deadline` (claim + 3600), который T-9 передаёт из job; по
  timeout вызывает `stop(timeout=10)`, затем force-remove;
- парсит JSONL (`text`, `tool_use`, `step_start`, `step_finish`, `error`,
  `retry`, `background_wait`), сохраняет финальный текст, session ID и usage;
  malformed lines игнорируются и считаются; содержимое событий и финальный
  текст не логируются, stderr — после redaction.
- removal выполняется в `finally`; если Docker не может удалить контейнер,
  ошибка логируется, а stale container добирает периодический container
  sweeper (`T-15`: label `reviewer-run`, только stale контейнеры неактивных
  run старше 24 ч).

## Миграции

```sh
# внутри стека
docker compose -f containers/compose.yaml run --rm migrate alembic current

# с host, если БД доступна
DATABASE_URL=postgresql+asyncpg://... uv run alembic upgrade head
```

`migrate` идемпотентен: повторный запуск на head — no-op. `alembic.ini` не
содержит DSN; URL берётся из `DATABASE_URL`.

## Образы и секреты

- `postgres` запинен по digest (`postgres:16-alpine@sha256:...`, PostgreSQL
  16.16 на 2026-12-02).
- Базовый `python:3.13-slim` тоже запинен по digest; `uv` — по версии
  `0.12.5`.
- B-образ основан на `ghcr.io/anomalyco/opencode:2.4.2@sha256:04c029de...` и
  работает non-root (uid 10002), `read_only`, `cap_drop: ALL`,
  `no-new-privileges`; писать можно только в tmpfs `/tmp`.
- В образы не копируются `.env`, `.venv`, тесты и Compose-файлы
  (`.dockerignore`); build context B открывает только
  `containers/b-entrypoint.sh` и `containers/b-env.sh`. Dockerfile не
  объявляет секретных `ARG`/`ENV`.
- C app работает non-root (`reviewer`, uid 10001), `read_only`,
  `cap_drop: ALL`, `no-new-privileges`; записывать можно только в run-root и
  tmpfs `/tmp`.

## D-079: Docker socket — высокий риск

C app монтирует `/var/run/docker.sock`, чтобы запускать ephemeral
B-контейнеры через `app.runner` (T-6, D-079). Это **высокие привилегии**:
доступ к socket фактически означает контроль над Docker host. Компрометация
C app = компрометация host. Риск принят пользователем для прототипа (D-079,
план W1 §10).

Обязательные митигации на следующие задачи:

- B не получает Docker socket, PAT, `DATABASE_URL`, webhook secret и host FS;
- B — non-root, read-only rootfs, только выделенная bridge-сеть
  `reviewer-provider` (control-network недоступна; egress наружу не ограничен,
  D-162, остаточный риск принят);
- run-root монтируется в C app и Docker daemon по одному пути; B видит только
  подкаталоги своего run;
- T-5/T-18 проверяют отсутствие socket/host FS у B и изоляцию от
  control-network (не доступ к провайдеру как allowlist — D-162).

T-5 реализовал B-образ и entrypoint с fail-closed проверкой env; T-6 добавил
runner `app.runner` (создание/старт/ожидание/логи/stop/timeout/remove) и
JSONL-парсер. T-15 добавил периодический container sweeper: worker получает
опциональный `DockerSdkClient` и удаляет stale контейнеры label `reviewer-run`,
не принадлежащие активным run. B подключается только
к `reviewer-provider`; default control network ему недоступна.

На Linux non-root пользователю нужен GID socket-а: `stat -c '%g'
/var/run/docker.sock` → `DOCKER_GID`/`group_add` (F-2). На macOS Docker Desktop
socket внутри контейнера обычно `root:root 0660`, поэтому нужен fallback
`DOCKER_GID=0`; это даёт worker-у root-group доступ к socket и является
принятым риском D-079. Worker healthcheck проверяет `os.access` к socket;
ошибка доступа видна также как `runner_docker_unavailable` при первом run.

## Test overlay

```sh
cd reviewer
cp containers/.env.example containers/.env   # заполнить POSTGRES_PASSWORD
docker compose -f containers/compose.yaml -f containers/compose.test.yaml up -d postgres
TEST_DATABASE_URL="postgresql+asyncpg://reviewer:<password>@127.0.0.1:55432/reviewer_test" \
  uv run pytest -q
docker compose -f containers/compose.yaml -f containers/compose.test.yaml down
```

Тесты создают/удаляют отдельные БД вида `<base>_<hex>` от
`TEST_DATABASE_URL`; базовое имя DSN должно оканчиваться на `_test`, поэтому
рабочая БД `reviewer` не затрагивается.
