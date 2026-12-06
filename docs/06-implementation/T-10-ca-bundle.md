# T-10 CA bundle — разделение host/container пути (D-111)

Статус: ready_for_verification
Фаза: `implement`
Волна: W1 — vertical slice
Эпик: E-? / T-10 (prerequisite)
Дата: 2026-12-03
Исполнитель: implementer
ID поручения: `T-10_ca_bundle` (взято из `state.yaml`, поле `next`; при
необходимости оркестратор может переименовать отчёт)

## 1. Цель и границы

Устранить подтверждённый риск: `B_CA_CERT_HOST_PATH` — host-путь, но preflight
`_is_readable_file` выполняется в процессе worker, куда этот файл не смонтирован.
В Compose worker видит только `RUN_ROOT`, config и Docker socket, поэтому
live-прогон падал бы с `runner_config_invalid`.

Сделано разделение по образцу `REVIEWER_CONFIG_HOST_PATH` /
`OPENCODE_CONFIG_DIR`:

- host-путь (`B_CA_CERT_HOST_PATH`) остаётся bind source для Docker daemon;
- container-путь (`B_CA_CERT_CONTAINER_PATH`) читает preflight внутри worker;
- Compose override `containers/compose.ca.yaml` монтирует PEM в worker и задаёт
  container-путь;
- обычный запуск без CA не меняется (базовый `compose.yaml` не тронут).

Вне объёма: изменение поведения B без CA, реальные live-вызовы, правка
process/spec/decomposition/плана и T-отчётов, коммиты и пуши.

Секреты не читались и не логировались (D-112); все значения в тестах —
dummy (`test-only`, `/srv/...`, `https://alfagen.example.invalid/v1`).

## 2. Изменённые файлы

Все пути — относительно `reviewer/`, кроме отчёта.

| Файл | Назначение |
|---|---|
| `app/config.py` | Новое поле `b_ca_cert_container_path` (`B_CA_CERT_CONTAINER_PATH`), валидатор абсолютного пути, `effective_b_ca_cert_container_path` |
| `app/runner.py` | Preflight проверяет container path; mount source — host path; fail closed при container path без host path; docstring/комментарии |
| `containers/compose.ca.yaml` | **Новый** override: worker получает volume + env, остальные сервисы не меняются |
| `.env.example` | `B_CA_CERT_CONTAINER_PATH=` с комментарием про override |
| `containers/.env.example` | `B_CA_CERT_CONTAINER_PATH=` с комментарием про `compose.ca.yaml` |
| `README.md` | Таблица переменных и CA-раздел: два пути, override, команда, `0644`, preflight по container path |
| `containers/README.md` | Секреты по процессам, переменные, CA-раздел, обязательные свойства B |
| `tests/test_config.py` | Default/blank/relative/absolute для container path + `effective_*` |
| `tests/test_runner.py` | Preflight по container path; mount source = host path; fail closed при container path без host path |
| `tests/test_compose.py` | Структурный тест override (static) + `docker compose config` (override добавляет worker volume+env, app/poller не меняются) + fail closed без `B_CA_CERT_HOST_PATH` |
| `tests/test_b_container.py` | `.env.example` содержит новый ключ; base compose без `B_CA_CERT_CONTAINER_PATH` у app/poller; docs-токены |
| `docs/06-implementation/T-10-ca-bundle.md` | Этот отчёт |

## 3. Что сделано

### 3.1. Конфиг (`app/config.py`)

- `b_ca_cert_container_path: Path | None = None` (env
  `B_CA_CERT_CONTAINER_PATH`), blank/whitespace → `None` через существующий
  `_empty_secret_is_unset`.
- `_validate_container_path`: `expanduser()`, требует абсолютный путь; сообщение
  `container paths must be absolute` (не путается с host-путями).
- Property `effective_b_ca_cert_container_path`: container path, если задан,
  иначе `b_ca_cert_host_path` (`None`, если CA не задан вообще). Для локальных
  прогонов host == container.
- Загрузка настроек по-прежнему не трогает файловую систему: существование и
  читаемость проверяет preflight.

### 3.2. Runner (`app/runner.py`)

- Preflight: `ca_container_path = settings.effective_b_ca_cert_container_path`;
  если задан и не проходит `_is_readable_file` → `runner_config_invalid`
  (`retryable=false`, `runner_config_invalid`) с сообщением, упоминающим
  `B_CA_CERT_CONTAINER_PATH`; путь и PEM в сообщение не попадают.
- Новый fail closed: `B_CA_CERT_CONTAINER_PATH` задан, а
  `B_CA_CERT_HOST_PATH` нет → `runner_config_invalid` (демон не сможет
  смонтировать файл; не угадываем source).
- Mount source остаётся `b_ca_cert_host_path` → `B_CA_TARGET`
  (`/opt/reviewer/ca/ca.pem`), `read_only=True`.
- B env при заданном CA: `NODE_EXTRA_CA_CERTS=B_CA_TARGET`,
  `SSL_CERT_FILE=B_CA_TARGET`.
- Без CA: 3 mounts, 2 env — прежнее поведение.
- Обновлены docstring модуля и комментарии (host path — для демона, container
  path — для preflight).

### 3.3. Compose override (`containers/compose.ca.yaml`)

Только сервис `worker`:

```yaml
services:
  worker:
    volumes:
      - "${B_CA_CERT_HOST_PATH:?...}:${B_CA_CERT_CONTAINER_PATH:-/opt/reviewer/ca/ca.pem}:ro"
    environment:
      B_CA_CERT_CONTAINER_PATH: "${B_CA_CERT_CONTAINER_PATH:-/opt/reviewer/ca/ca.pem}"
```

- Не задан `B_CA_CERT_HOST_PATH` → Compose падает с явной ошибкой (fail closed).
- `app`/`poller`/`postgres`/`migrate` и базовый `compose.yaml` не меняются.
- Никаких секретов, PEM и приватных ключей в файле нет.
- Команда live-оператора:
  `docker compose -f containers/compose.yaml -f containers/compose.ca.yaml up -d`.

### 3.4. Документация

- `reviewer/README.md`: таблица переменных (`B_CA_CERT_HOST_PATH` — bind
  source, `B_CA_CERT_CONTAINER_PATH` — preflight), раздел TLS/внутренний CA
  переписан: два пути, override-файл, команда, `chmod 0644` (uid `10001`
  читает), `uv run`-случай (host == container), объяснение, почему путей два,
  preflight по container path.
- `containers/README.md`: строка в таблице секретов, описания обеих переменных,
  CA-раздел с override-файлом и reference `docker run`, обязательные свойства
  B (mount source — host path, preflight — container path). Убрано прежнее
  указание «смонтируйте каталог вручную / путь должен совпадать».
- `.env.example` (reviewer и containers): `B_CA_CERT_CONTAINER_PATH=`, комментарий,
  что в Compose значение и worker-bind задаёт `containers/compose.ca.yaml`.

## 4. Тесты

Добавлено/обновлено:

- `tests/test_config.py`
  - `EXPECTED_DEFAULTS`: `b_ca_cert_container_path = None`;
  - `test_blank_host_paths_are_unset` расширен на `B_CA_CERT_CONTAINER_PATH`;
  - `test_ca_cert_container_path_is_absolute_and_not_required_to_exist`;
  - `test_ca_cert_container_path_must_be_absolute`;
  - `test_effective_ca_cert_container_path_defaults_to_host_path`;
  - `test_effective_ca_cert_container_path_prefers_container_path`;
  - `test_effective_ca_cert_container_path_is_none_without_ca`.
- `tests/test_runner.py`
  - `test_internal_ca_preflight_checks_worker_visible_container_path` — host path
    `/srv/...` не существует, container path существует → ok; mount source =
    host path; target = `B_CA_TARGET`; env выставлены;
  - `test_internal_ca_fails_closed_when_container_path_is_missing` — host path
    существует, container path отсутствует → `runner_config_invalid`, B не
    создаётся, путь не утекает в сообщение;
  - `test_container_ca_path_without_host_path_fails_closed`.
- `tests/test_compose.py`
  - `test_ca_override_is_optional_and_does_not_change_base_compose` (static:
    только worker, нет лишних сервисов/volumes, нет PEM);
  - `test_ca_override_adds_worker_volume_and_env_only` (`docker compose config`:
    app/poller/postgres/migrate идентичны base, worker +1 volume с
    `read_only`, env `B_CA_CERT_CONTAINER_PATH`);
  - `test_ca_override_requires_host_ca_path` (fail closed без host path).
- `tests/test_b_container.py`
  - оба `.env.example` содержат пустой `B_CA_CERT_CONTAINER_PATH`;
  - base compose: `B_CA_CERT_CONTAINER_PATH` отсутствует у app/poller;
  - docs-тест требует `B_CA_CERT_CONTAINER_PATH`, `compose.ca.yaml`,
    `preflight`, `0644` в обоих README.

Существующий `test_internal_ca_adds_read_only_mount_and_tls_env` оставлен и
проверяет обратную совместимость (только host path → container path совпадает
с host path).

## 5. Команды и результаты

Рабочий каталог — `reviewer/`.

| Команда | Результат |
|---|---|
| `TEST_DATABASE_URL=postgresql+asyncpg://reviewer:test-only@127.0.0.1:55433/reviewer_test uv run pytest -q` | `899 passed, 1 warning in 59.65s` |
| `env -u TEST_DATABASE_URL uv run pytest -q` | `734 passed, 165 skipped, 1 warning in 11.94s` |
| `uv run ruff check .` | `All checks passed!` |
| `uv run ruff format --check .` | `76 files already formatted` |
| `uv run mypy app tests` | `Success: no issues found in 66 source files` |
| `uv lock --check` | `Resolved 44 packages in 3ms` |
| `POSTGRES_PASSWORD=test-only docker compose -f containers/compose.yaml config` | exit 0 (базовый стек без CA не изменился) |
| `POSTGRES_PASSWORD=test-only B_CA_CERT_HOST_PATH=/tmp/ca.pem docker compose -f containers/compose.yaml -f containers/compose.ca.yaml config` | exit 0; worker: bind `source=/tmp/ca.pem`, `target=/opt/reviewer/ca/ca.pem`, `read_only=true`, env `B_CA_CERT_CONTAINER_PATH=/opt/reviewer/ca/ca.pem`; app/poller — без CA volume и без `*_CA_CERT_*` |

Дополнительная проверка fail closed:

```
$ B_CA_CERT_HOST_PATH= POSTGRES_PASSWORD=test-only docker compose \
    -f containers/compose.yaml -f containers/compose.ca.yaml config
exit=1
error while interpolating services.worker.volumes.[]: required variable
B_CA_CERT_HOST_PATH is missing a value: set B_CA_CERT_HOST_PATH to an absolute
host path to the PEM bundle
```

## 6. Evidence

- Runner preflight/overlay: `tests/test_runner.py::test_internal_ca_preflight_checks_worker_visible_container_path`,
  `::test_internal_ca_fails_closed_when_container_path_is_missing`,
  `::test_container_ca_path_without_host_path_fails_closed`.
- Конфиг: `tests/test_config.py::test_effective_ca_cert_container_path_*`,
  `::test_ca_cert_container_path_must_be_absolute`.
- Compose: `tests/test_compose.py::test_ca_override_*` (структурный + реальный
  `docker compose config`); полный прогон `tests/test_compose.py` — 16 passed.
- Probe `docker compose config` (см. §5): base exit 0; overlay exit 0 с
  worker-only volume/env; без host path — exit 1.

## 7. Риски и открытые вопросы

- R-1 (LOW): `B_CA_CERT_CONTAINER_PATH` без `B_CA_CERT_HOST_PATH` теперь
  fail closed. Это новое поведение, но оно предотвращает невалидный bind;
  документация и тест покрывают.
- R-2 (LOW): override задаёт default container path `/opt/reviewer/ca/ca.pem`
  внутри worker. Совпадает с `B_CA_TARGET`, но это разные namespace (worker vs
  B); путаницы нет, т.к. mount source — host path.
- R-3 (INFO): `docker compose config` в тестах требует установленный Compose;
  без него тесты skip (существующий паттерн `_require_docker_compose`).
- Открытый вопрос: live-прогон с реальным PEM остаётся за оркестратором
  (D-112); реализация проверена dummy-значениями и структурными тестами.
- Информация: правка `compose.yaml` не выполнялась — базовый стек без CA
  сохраняет прежние 3 mounts / 2 env.

## 8. Готовность

`READY_FOR_VERIFICATION`
