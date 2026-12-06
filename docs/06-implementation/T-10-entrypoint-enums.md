# T-10 entrypoint и сравнения enum — двойной импорт `app.worker` (D-116)

Статус: `ready_for_verification`
Фаза: `implement`
Волна: W1 — vertical slice
Задача: T-10 (prerequisite fix по итогам live-прогона)
Дата: 2026-12-03
Исполнитель: implementer
ID поручения: `T-10_entrypoints` (взято из `state.yaml`, `next:
T-10_entrypoints`)

## 1. Симптом и причина

Compose запускал worker как `python -m app.worker`. Модуль исполнялся как
`__main__`, а затем импортировался ещё раз как `app.worker` (его импортирует
`app/executor.py`: `from app.worker import ExecutionResult, ExecutionStatus,
RunContext`). В процессе оказывались **два разных класса** `ExecutionStatus`.

Последствия в БД после успешной публикации:

- `runs.status = published`, `runs.error_code = 'published'`,
  `runs.review_id = NULL`, `runs.published_at = NULL`;
- в логе при этом `executor_published ... review_id=6160504444`.

Причина: `_apply_execution_result` сравнивал член чужой копии enum с локальным
классом через `is` → всегда `False`, поэтому ветка `published` не выполнялась,
а `error_code` получал `reason`. Та же ошибка в проверке
`result.status is ExecutionStatus.RETRY` давала `KeyError` в маппинге
`job_status` (это не попадало в `job_status`-dict).

Проверка на реальном коде (без сети, dummy):

```
classes distinct: True
old check `status is ExecutionStatus.PUBLISHED` -> False
new check `status == ExecutionStatus.PUBLISHED` -> True
old retry check `is ExecutionStatus.RETRY` -> False
old flow with foreign RETRY -> KeyError (as diagnosed)
```

## 2. Изменённые файлы

Все пути — относительно `reviewer/`, кроме отчёта.

| Файл | Назначение |
|---|---|
| `app/worker_entry.py` | **Новый** тонкий entrypoint: `from app.worker import main`, `main()` только под `if __name__ == "__main__"`, `__all__ = ["main"]` |
| `app/poller_entry.py` | **Новый** симметричный entrypoint для poller |
| `app/worker.py` | `_apply_execution_result`: сравнения по значению, нормализация `ExecutionStatus(result.status)`, маппинг `job_status` по строковым значениям; `worker_unexpected_review_id`; `_finish`/`_apply_execution_result` — `JobStatus` по `==`; `if __name__ == "__main__"` заменён на fail-loud `SystemExit` |
| `app/poller.py` | `PollOutcome`/`EnqueueOutcome` по `==`; docstring → `python -m app.poller_entry`; fail-loud `SystemExit` вместо `main()` под guard |
| `app/executor.py` | `ExecutionStatus`/`PublicationStatus` по `==`/`!=` |
| `app/webhook.py` | `EnqueueOutcome` по `==` (4 ветки) |
| `app/dry_run.py` | `ExecutionStatus.SKIPPED` по `==`/`!=` |
| `app/queue.py` | `EventAction.SYNCHRONIZE` по `==` |
| `app/webhook_payload.py` | `EventAction.READY_FOR_REVIEW` по `!=` |
| `app/diff_positions.py` | `Side.LEFT` по `==` |
| `app/review_validation.py` | `IssueCode.*` по `==` (2 места) |
| `containers/compose.yaml` | `worker` → `["python","-m","app.worker_entry"]`, `poller` → `["python","-m","app.poller_entry"]`; env/mounts не менялись |
| `README.md` | Все упоминания процесса: `app.worker_entry` / `app.poller_entry`; новый абзац про запрет `-m app.worker` и сравнение по значению |
| `containers/README.md` | Таблица сервисов и абзац про порядок запуска: entrypoint-ы и запрет `-m app.worker`/`-m app.poller` |
| `tests/test_entrypoints.py` | **Новый** файл: 8 тестов (см. §3.4) |
| `tests/test_worker.py` | 3 новых регрессионных теста на дублированный модуль + `worker_unexpected_review_id`; helper `_load_duplicate_worker_module` |
| `tests/test_compose.py` | Команды worker/poller обновлены; новый тест base + CA overlay |
| `tests/test_imports.py` | Импорт `app.worker_entry`/`app.poller_entry`, тождество `main` |

`app/runner.py` в объёме не менялся: в нём параллельно работает другая
сессия (F-2, отдельное поручение). При прогоне `ruff format --check` одна
строка этого файла оказалась неотформатированной; я применил к файлу
только whitespace-нормализацию (`ruff format app/runner.py`, изменение
исключительно переносов строк в одном `return`), чтобы общий гейт
форматирования проходил. Логику файла я не трогал.

## 3. Что сделано

### 3.1. Entrypoint-ы (главное)

`app/worker_entry.py`:

```python
from app.worker import main

__all__ = ["main"]

if __name__ == "__main__":
    main()
```

`app/poller_entry.py` — то же для `app.poller`. Пакетный модуль импортируется
один раз под каноническим именем, второй копии не возникает.

`app/worker.py` и `app/poller.py` сохранили `main()` (его вызывают entrypoint-ы
и тесты), но больше не запускают себя: под `if __name__ == "__main__"` стоит
`raise SystemExit(...)` с указанием правильной команды. Это fail-loud: старый
`python -m app.worker` из внешнего runbook-а или старого compose-файла не
стартует молча с испорченной моделью, а падает с понятным сообщением.

### 3.2. Защита от повторения (defense in depth)

Все сравнения членов StrEnum в указанных модулях заменены на сравнение по
значению (`==`/`!=`). Затронуты `ExecutionStatus`, `JobStatus`, `RunStatus`
(через `_ACTIVE_RUN_TO_STATUS` и `.value`), `EnqueueOutcome`,
`PublicationStatus`, `PollOutcome`, `Trigger`/`Purpose` (уже были по
`.value`), `Side`, `EventAction`, `IssueCode`. `is None`/`is True` и сравнения
ORM-объектов не тронуты.

В `_apply_execution_result`:

- `status = ExecutionStatus(result.status)` — член чужой копии нормализуется в
  локальный класс (StrEnum конструируется из равного значения);
- маппинг `job_status` теперь ключуется строковыми значениями
  (`ExecutionStatus.PUBLISHED.value`), а не самими членами, поэтому даже
  ненормализованный член чужого класса не даст `KeyError`;
- проверки результата остались на `==`, что и делает поведение устойчивым к
  дублированной копии модуля.

### 3.3. Fail loud

- `review_id` без `published` → `worker_unexpected_review_id` (ERROR, только
  `job`/`run`/`status`, без секретов и текста review);
- существующий fail-closed `review_id_missing` при `published` без
  `review_id` сохранён без изменений.

### 3.4. Тесты

**`tests/test_entrypoints.py`** (8, без БД, без сети):

1. `test_duplicate_worker_module_has_distinct_enum_classes` — второй файл-модуль
   даёт отдельный `ExecutionStatus`, но тот же `JobStatus` (из `app.models`);
   члены разных классов равны по значению.
2. `test_entrypoints_import_package_module_under_canonical_name` — импорт
   entrypoint-ов не создаёт второй `app.worker`/`app.poller` в `sys.modules`
   и `entrypoint.main is package.main`.
3. `test_entrypoint_is_a_thin_guarded_shim[worker|poller]` — AST-entrypoint-а:
   один `from app.<pkg> import main`, `main()` только внутри guard-а, нет
   top-level вызова.
4. `test_package_modules_refuse_direct_main_execution[worker|poller]` —
   `python -m app.worker` / `-m app.poller` завершается ненулевым кодом,
   сообщение указывает entrypoint, `worker_claimed`/`poller_started` в
   stderr отсутствуют.
5. `test_importing_entrypoint_does_not_start_the_process[worker|poller]` —
   импорт в отдельном процессе не загружает settings/цикл, печатает только
   entrypoint-модули.

**`tests/test_worker.py`** (3, PostgreSQL, dummy, без сети):

- `test_published_result_from_duplicate_module_persists_review_fields` —
  регрессия live-бага: `ExecutionResult` собран из *чужой* копии `app.worker`
  (`spec_from_file_location`), worker сохраняет `review_id=123`,
  `review_url`, `published_at`, `error_code is None`,
  `status=published`. **На текущем (pre-fix) коде падает:**
  `assert run["review_id"] == 123 → assert None == 123`.
- `test_foreign_retry_status_requeues_instead_of_key_error` — чужой `RETRY`
  реквьюит job, а не падает с `KeyError`. **На pre-fix коде падает:**
  `worker_unhandled_error ... error_type=KeyError`, outcome `failed`.
- `test_non_published_result_with_review_id_logs_unexpected_review_id` —
  `skipped` + `review_id` → ERROR-лог, `runs.review_id IS NULL`.

**`tests/test_compose.py`**: команды обновлены на entrypoint-ы; новый
`test_worker_and_poller_start_via_package_entrypoints` проверяет `docker compose
config` для base и `compose.ca.yaml` overlay: `app.worker_entry` /
`app.poller_entry` присутствуют, `-m app.worker`/`-m app.poller` отсутствуют,
env/mounts worker/poller не изменились (CA-overlay по-прежнему добавляет ровно
один volume + env).

**`tests/test_imports.py`**: импортируются оба entrypoint-а, `main` совпадает с
пакетным.

## 4. Команды и результаты

Все команды — из `reviewer/`, dummy-окружение, сеть не использовалась.

| Команда | Результат |
|---|---|
| `TEST_DATABASE_URL=postgresql+asyncpg://reviewer:test-only@127.0.0.1:55433/reviewer_test uv run pytest -q` | `917 passed, 1 warning in 54.30s` |
| `env -u TEST_DATABASE_URL uv run pytest -q` | `749 passed, 168 skipped, 1 warning in 12.64s` |
| `uv run ruff check .` | `All checks passed!` |
| `uv run ruff format --check .` | `79 files already formatted` |
| `uv run mypy app tests` | `Success: no issues found in 69 source files` |
| `uv lock --check` | `Resolved 44 packages in 2ms` |
| `POSTGRES_PASSWORD=test-only docker compose -f containers/compose.yaml config` | `rc=0`; `worker: [python, -m, app.worker_entry]`, `poller: [python, -m, app.poller_entry]`; `group_add`, run-root/config/docker-socket mounts и env worker-а не изменились |
| `POSTGRES_PASSWORD=test-only B_CA_CERT_HOST_PATH=/srv/reviewer/secrets/alfa-ca.pem docker compose -f containers/compose.yaml -f containers/compose.ca.yaml config` | `rc=0`; entrypoint-ы на месте, CA-overlay добавляет только `ca.pem` volume + `B_CA_CERT_CONTAINER_PATH` |
| `uv run python -m app.worker` | `rc=1`, stderr `run \`python -m app.worker_entry\`, not \`python -m app.worker\`` |
| `uv run python -m app.poller` | `rc=1`, аналогично для poller |

Конкретные dummy-команды Compose-проверки (без `.env`, все секреты — dummy):

```
env POSTGRES_PASSWORD=test-only GITHUB_PAT=dummy GITHUB_WEBHOOK_SECRET=dummy \
    ALFAGEN_API_KEY=dummy ALFAGEN_BASE_URL=https://example.invalid \
    docker compose -f containers/compose.yaml config
```

## 5. Evidence: регрессионные тесты падают на pre-fix коде

Проверено прямым временным откатом двух сравнений в `app/worker.py`
(`== → is`, удаление `ExecutionStatus(result.status)` и перевод
`job_status`-dict на члены enum), прогон целевых тестов, затем восстановление
из бэкапа (`md5` до/после совпал):

```
FAILED tests/test_worker.py::test_published_result_from_duplicate_module_persists_review_fields
E       assert None == 123          # review_id не сохранился

FAILED tests/test_worker.py::test_foreign_retry_status_requeues_instead_of_key_error
E       AssertionError: assert <WorkerOutcome.FAILED> is <WorkerOutcome.REQUEUED>
ERROR   app.worker:worker.py:455 worker_unhandled_error ... error_type=KeyError
```

После восстановления — оба теста проходят в составе полного прогона.

## 6. Риски и замечания

- **`app/runner.py`**: файл параллельно правит другая сессия (F-2). Моё
  единственное касание — whitespace-нормализация одного `return`, без правки
  логики. Если обе сессии закончат одновременно, конфликт формата возможен;
  повторный `ruff format --check` его покажет.
- **Поведение при `-m app.worker`**: вместо тихого запуска процесс падает с
  `SystemExit`. Если внешний runbook (вне репозитория) всё ещё использует
  старую команду, он увидит явную ошибку — это намеренно.
- `sys.modules`-проверка entrypoint-ов в тестах выгружает `app.worker_entry` /
  `app.poller_entry` в `finally`; повторные тесты в одной сессии не накапливают
  состояние.
- Остальные члены enum (`Trigger`, `Purpose`, `Severity`, `DeliveryStatus`)
  сравнивались по `.value`/строке и до правки; отдельного теста на них не
  добавлял — это не меняющаяся логика.

## 7. Открытые вопросы

- Нет. Все требуемые пункты поручения закрыты; live-прогон с реальными
  `GITHUB_PAT`/`ALFAGEN_API_KEY` выполняет оркестратор (D-112).

## 8. Как воспроизвести

```sh
cd reviewer
TEST_DATABASE_URL=postgresql+asyncpg://reviewer:test-only@127.0.0.1:55433/reviewer_test uv run pytest -q
env -u TEST_DATABASE_URL uv run pytest -q
uv run ruff check . && uv run ruff format --check . && uv run mypy app tests && uv lock --check
POSTGRES_PASSWORD=test-only docker compose -f containers/compose.yaml config | grep -E 'app\.(worker|poller)_entry'
```
