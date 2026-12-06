# T-10 CA fix-2 — классификация create-ошибки CA-mount и текст preflight

Статус: ready_for_verification
Фаза: `implement`
Волна: W1 — vertical slice
Задача: T-10 (исправление findings F-2 и F-4 по
`docs/07-verification/T-10-ca-bundle.md`; fix-3 — findings F-2/F-3 по
`docs/07-verification/T-10.md`)
Дата: 2026-12-03
Исполнитель: implementer
ID поручения: `T-10-ca-fix2`

## 1. Объём

**Первая итерация (fix-2)** закрыла два findings проверки
`docs/07-verification/T-10-ca-bundle.md`:

- **F-2 (MINOR)** — `DockerClientError` при `create_container` из-за
  недоступного host-пути CA классифицировался как transient
  (`runner_create_failed`/`DOCKER`/`retryable=True`) и сохранял абсолютный
  host-путь в `runs.error_message`.
- **F-4 (NIT)** — preflight-сообщение при заданном только
  `B_CA_CERT_HOST_PATH` упоминало `B_CA_CERT_CONTAINER_PATH`, которого оператор
  не задавал, и не подсказывало про Compose-overlay.

**Fix-3** закрывает два findings проверки `docs/07-verification/T-10.md`:

- **F-2 (MINOR)** — `_is_ca_mount_failure` атрибутировал CA любую
  create-ошибку с общей mount-фразой, из-за чего отказ монтирования
  repo/input/config давал ложный терминальный CONFIG с текстом про CA.
- **F-3 (MINOR)** — тест «импорт entrypoint-а без side effects» не проверял
  своё утверждение (mutation с `load_settings()` на импорте оставался зелёным).

Вне объёма и не тронуто: `app/worker.py`, `app/executor.py`, `app/poller.py`,
`app/queue.py`, `app/publisher.py`, `app/webhook.py`, `app/dry_run.py`,
`app/worker_entry.py` (только временные mutation-правки, откачены),
`app/poller_entry.py` (то же), compose-файлы, spec, decomposition, план W1,
`state.yaml`, `decision-log.md`. `app/config.py` не менялся (валидация
абсолютности host/container путей уже была и используется как
preflight-гарантия).

Соблюдение D-112: `.env`/`reviewer/containers/.env` не читались, env с
токенами не печатался, live-вызовов к GitHub/Alfagen не было, в тестах только
dummy-значения (`test-only`, `/srv/reviewer/secrets/alfa-ca.pem`).

## 2. Изменения

### 2.1. `app/runner.py`

Раздел описывает **итоговое** состояние после fix-3 (§4a); в первой итерации
fix-2 атрибуция была шире и включала общие mount-фразы (это и стало находкой
F-2 повторной проверки).

1. **Preflight host path (F-2, п.1).** Существование host-пути из worker'а
   проверить нельзя (Docker daemon резолвит его в host namespace), поэтому
   вместо `stat` — перехват ошибки создания. Гарантия «путь абсолютный» уже
   даётся `Settings._validate_host_path` (`app/config.py:178-190`) на загрузке
   конфигурации; preflight дополнительно проверяет только worker-видимый
   container path, как раньше.
2. **Классификация create-ошибки (F-2, п.2).** Добавлено безопасное
   сообщение `_CA_MOUNT_MESSAGE`
   («B_CA_CERT_HOST_PATH must point to a PEM file visible to the Docker
   daemon»). В ветке `except DockerClientError` у `create_container`:

   - CA-mount присутствует в spec **и** текст ошибки демона содержит
     нормализованный CA host path (`str(Path(...))`, вхождение подстрокой —
     путь может быть в кавычках/с префиксом) → `runner_config_invalid` /
     `RunnerErrorKind.CONFIG` / `retryable=False` с сообщением
     `_CA_MOUNT_MESSAGE` (без пути и без текста демона);
   - иначе — `runner_create_failed` / `DOCKER` / `retryable=True`. Общие
     mount-фразы (`invalid mount config`, `bind source path does not exist`,
     `no such file or directory`) **больше не** считаются признаком CA: демон
     использует их для любого bind-источника (F-2 повторной проверки).

   Проверка `spec.mounts` исключает ложное срабатывание, если CA-mount
   почему-то не попал в spec. Если демон не печатает путь, атрибуции нет —
   сохраняется прежнее transient-поведение (fail-safe, без ложного CONFIG).
3. **Санитизация (F-2, п.3).** `_secret_values()` теперь включает
   `str(b_ca_cert_host_path)` и `str(b_ca_cert_container_path)` (если заданы),
   поэтому `_sanitize`/`_sanitize_stderr` редактируют их во всех сообщениях и
   stderr. Сами значения не логируются: они попадают только в список
   redaction-подстановок.
4. **Текст preflight (F-4).** Если `b_ca_cert_container_path` не задан, а
   worker-видимый путь (== host path) нечитаем, сообщение:
   «B_CA_CERT_HOST_PATH must be readable inside the worker; set
   B_CA_CERT_CONTAINER_PATH and use containers/compose.ca.yaml when running
   under Compose». Если container path задан — прежний текст про
   `B_CA_CERT_CONTAINER_PATH`.

### 2.2. `tests/test_runner.py`

- `test_internal_ca_preflight_checks_worker_visible_container_path` заменён на
  `test_internal_ca_host_mount_failure_is_a_config_error`: preflight проходит по
  container path, fake client бросает `DockerClientError` с текстом
  `invalid mount config ... bind source path does not exist: <host path>` →
  `runner_config_invalid`/`CONFIG`/`retryable=False`, точное безопасное
  сообщение, host path и `alfa-ca.pem` отсутствуют в `error_message`,
  `fake.created == 0`; при этом в spec mount source остаётся host-путём и
  TLS-env выставлены (preflight не «съел» CA).
- `test_internal_ca_generic_create_error_stays_transient`: generic
  `DockerClientError("create failed")` при заданном CA — по-прежнему
  `runner_create_failed`/`DOCKER`/`retryable=True`.
- **Уточнение F-2 (fix-3, после проверки T-10):** атрибуция CA сужена до
  наличия CA host path в тексте ошибки; добавлены тесты
  `test_internal_ca_does_not_claim_a_repo_bind_failure` (CA задан, ошибка про
  repo bind source → `runner_create_failed`/DOCKER/retryable),
  `test_internal_ca_host_path_is_attributed_in_quoted_daemon_text` (путь в
  кавычках → CONFIG, путь отредактирован),
  `test_internal_ca_mount_error_without_paths_stays_transient` (mount-фраза без
  путей → transient, fail-safe),
  `test_generic_bind_mount_failure_without_ca_stays_transient` (без CA → DOCKER).
- `test_internal_ca_path_is_redacted_from_stderr`: CA host path в stderr
  редактируется (`alfa-ca.pem` и полный путь отсутствуют).
- `test_missing_ca_bundle_fails_closed_before_create` расширен проверкой
  текста F-4 (сообщение начинается с `B_CA_CERT_HOST_PATH must be readable
  inside the worker` и содержит `containers/compose.ca.yaml`).
- `test_internal_ca_fails_closed_when_container_path_is_missing` дополнен
  проверкой, что при явно заданном container path сообщение называет именно
  `B_CA_CERT_CONTAINER_PATH`.
- Существующий тест «без CA generic ошибка → `runner_create_failed`» —
  `test_create_failure_returns_create_failed` (без CA) остался без изменений и
  зелёный.

## 3. Проверки первой итерации fix-2

Рабочий каталог — `reviewer/`; PostgreSQL `reviewer-test-postgres-1` на
`127.0.0.1:55433` (контейнер не трогался), все значения dummy.

| Команда | Результат |
|---|---|
| `uv run pytest -q tests/test_runner.py tests/test_config.py` | `175 passed in 1.73s` |
| `uv run pytest -q tests/test_runner.py -k ca` | `12 passed, 31 deselected` |
| `uv run pytest -q tests/test_b_container.py` | `19 passed` |
| `uv run pytest -q tests/test_no_secrets.py tests/test_docker_client.py` | `25 passed` |
| `uv run ruff check app/runner.py app/config.py tests/test_runner.py` | `All checks passed!` |
| `uv run ruff format --check app/runner.py tests/test_runner.py` | `2 files already formatted` |
| `uv run mypy app/runner.py` | `Success: no issues found in 1 source file` |

Ограничение первой итерации: параллельное поручение правило
`app/worker.py`/`executor.py`/`poller.py`/`queue.py`/`publisher.py`/`webhook.py`/
`dry_run.py`/compose и добавляло entrypoints, поэтому прогонялись только файлы
своей зоны. Полные и актуальные repo-wide цифры — в §6.

## 4. Evidence (fix-2)

- `reviewer/app/runner.py:79-84` — безопасное сообщение (mount-маркеры удалены).
- `reviewer/app/runner.py:268-290` — ветка `create_container` с разделением
  CONFIG/DOCKER.
- `reviewer/app/runner.py:465-491` — preflight-сообщение по F-4.
- `reviewer/app/runner.py:526-534` — CA mount и TLS-env B.
- `reviewer/app/runner.py:900-909` — CA-пути в redaction-наборе.
- `reviewer/tests/test_runner.py:329-386` — базовые тесты fix-2 (CA mount/env,
  fail closed).
- `reviewer/tests/test_runner.py:513-540` — явный container path в сообщении.

Evidence fix-3 (после проверки T-10, F-2/F-3) — в §4a.

## 4a. Fix-3 (после проверки `docs/07-verification/T-10.md`, F-2/F-3)

Проверка T-10 нашла два MINOR в этой же зоне; исправлены поверх fix-2:

### F-2 — атрибуция CA сужена до явного CA host path

- `app/runner.py`: константа `_CA_MOUNT_ERROR_MARKERS` удалена. Раньше любая
  create-ошибка с `invalid mount config` / `bind source path does not exist`
  (общие фразы демона для **любого** bind source) при заданном CA превращалась
  в терминальный `runner_config_invalid`/CONFIG с текстом про CA. Теперь
  `_is_ca_mount_failure` возвращает `True` только если:
  1. `B_CA_CERT_HOST_PATH` задан;
  2. в spec есть mount с target `B_CA_TARGET`;
  3. в тексте ошибки демона встречается нормализованный CA host path
     (`str(Path(str(host_path)))` и `expanduser()`, вхождение подстрокой —
     допускает кавычки и префикс URI/текста).

  Иначе — `runner_create_failed`/`DOCKER`/`retryable=True`. Если демон не
  печатает путь, атрибуции нет (fail-safe, без ложного CONFIG).
- Docstring/комментарии `runner.py` (модульный и в `except`) обновлены:
  атрибуция только по CA path, иные mount-ошибки — transient.
- `README.md` п.4 раздела «TLS и внутренний CA» приведён в соответствие.
- `tests/test_runner.py`: +4 теста (repo bind failure, quoted CA path, mount
  без путей, generic bind failure без CA).

Mutation-проверка атрибуции (only-by-path): временное возвращение `True` по
общей фразе без пути ломает `test_internal_ca_does_not_claim_a_repo_bind_failure`
и `test_internal_ca_mount_error_without_paths_stays_transient`
(`runner_create_failed` → `runner_config_invalid`).

### F-3 — тест импорта entrypoint-а

`tests/test_entrypoints.py::test_importing_entrypoint_does_not_start_the_process`
переписан. Теперь в subprocess:

- env заведомо невалиден и отвергается валидаторами
  (`ALLOWLIST_REPOS=`, `OPENCODE_IMAGE=not a valid image reference`,
  `B_CA_CERT_HOST_PATH=relative/ca.pem`) — `load_settings()` упал бы с
  `ValidationError`; `DATABASE_URL=not-a-url` добавлен как ещё одно «грязное»
  значение (формат URL там не валидируется и детектором не является);
- `app.config.load_settings` заменён spy **до** импорта entrypoint-а; spy
  считает вызовы (второй, независимый от env детектор);
- проверяется `rc == 0`, наличие модуля в `sys.modules`,
  `load_settings_calls=0`.

Mutation-проверка F-3: `load_settings()` на импорте `worker_entry.py` и
`poller_entry.py` (с невалидным и с валидным аргументом) → тест **падает**
(`rc=1` и/или `load_settings_calls=1`); после откатa — зелёный.

### Evidence fix-3 (актуальные строки)

- `reviewer/app/runner.py:598-624` — `_is_ca_mount_failure`, атрибуция только по
  нормализованному CA host path (generic-фразы не учитываются).
- `reviewer/tests/test_runner.py:389-419` — repo bind failure при заданном CA
  остаётся transient.
- `reviewer/tests/test_runner.py:420-452` — CA path в кавычках → CONFIG.
- `reviewer/tests/test_runner.py:453-473` — mount-ошибка без путей → transient.
- `reviewer/tests/test_runner.py:474-491` — generic bind failure без CA →
  transient.
- `reviewer/tests/test_entrypoints.py:147-206` — усиленный тест импорта
  entrypoint-а (invalid env + spy на `load_settings`).
- `reviewer/README.md` (раздел «TLS и внутренний CA»), п.4 — атрибуция по CA
  host path; ошибки других bind source остаются transient.

## 5. Риски и остаточное

- Классификация опирается на текст ошибки Docker и **только на наличие
  CA host path** в нём. Проверено на реальном формате демона
  (`invalid mount config for type "bind": bind source path does not exist:
  <source>` — source печатается). Если демон/локаль не печатает путь,
  атрибуции не будет: сработает transient-поведение
  (`runner_create_failed`/`DOCKER`/`retryable=True`) — fail-safe, без ложного
  CONFIG. Путь при этом всё равно редактируется через `_secret_values`.
- Ошибка mount другого bind source (repo/input/config) при заданном CA больше
  **не** атрибутируется CA: в тексте нет CA path, поэтому результат —
  `runner_create_failed`/`DOCKER`/`retryable=True` (тест
  `test_internal_ca_does_not_claim_a_repo_bind_failure`). Общие фразы демона
  (`invalid mount config`, `bind source path does not exist`,
  `no such file or directory`) больше не являются признаком CA — они
  используются для любого bind-источника.
- Существование host-пути по-прежнему проверяет только daemon (Q-T10CA-3);
  закрыта классификация и утечка, не сама невозможность `stat`.
- Ложноположительный сценарий остаётся теоретически возможным: если CA path
  окажется подстрокой пути другого mount (например, CA-файл лежит в каталоге
  repo), ошибка про этот mount будет атрибутирована CA. Практически исключено:
  `B_CA_CERT_HOST_PATH` по spec §14 и README задаётся вне репозитория
  («PEM не в репозитории»), и пути run принадлежат `RUN_ROOT`.

## 6. Проверки fix-3 (фактический прогон)

Рабочий каталог — `reviewer/`; PostgreSQL `reviewer-test-postgres-1`
(127.0.0.1:55433) не изменялся; значения dummy.

| Команда | Результат |
|---|---|
| `TEST_DATABASE_URL=postgresql+asyncpg://reviewer:test-only@127.0.0.1:55433/reviewer_test uv run pytest -q` | `921 passed, 1 warning in 81.49s` |
| `env -u TEST_DATABASE_URL uv run pytest -q` | `753 passed, 168 skipped` |
| `uv run ruff check .` | `All checks passed!` |
| `uv run ruff format --check .` | `79 files already formatted` |
| `uv run mypy app tests` | `Success: no issues found in 69 source files` |
| `uv lock --check` | `Resolved 44 packages in 3ms` |
| `uv run pytest -q tests/test_entrypoints.py` | `8 passed` |
| `uv run pytest -q tests/test_runner.py -k "ca or create"` | `20 passed, 27 deselected` |

Mutation-проверки (временные правки, затем откат; entrypoint-файлы и
`app/runner.py` восстановлены — md5 совпадает с версией до мутации):

| Мутация | Эффект |
|---|---|
| `load_settings()` (env) в `worker_entry.py` / `poller_entry.py` | тест **падает**: `ValidationError` (3 ошибки валидации) → `rc=1` |
| `load_settings({"ALLOWLIST_REPOS": "owner/repo"})` в `worker_entry.py` | тест **падает**: `load_settings_calls=1` (spy-детектор), `rc=1` |
| Возврат `True` по общей mount-фразе без пути (эмуляция старой эвристики) | `test_internal_ca_does_not_claim_a_repo_bind_failure` и `test_internal_ca_mount_error_without_paths_stays_transient` падают: ожидался `runner_create_failed`, получен `runner_config_invalid` |

## 7. Готовность

`READY_FOR_VERIFICATION`
