# T-10 safe.directory — checkout после `lock_down` (dubious ownership)

Статус: ready_for_verification
Фаза: `implement`
Волна: W1 — vertical slice
Задача: T-10 (prerequisite fix, live-прогон)
Дата: 2026-12-03
Исполнитель: implementer
ID поручения: `T-10_safe_directory` (оркестратор ID в задании не указал;
отчёт создан отдельным файлом, существующие `T-10-ca-bundle.md` и
`T-10.md` не изменялись)

## 1. Симптом и причина

Live-прогон worker падал с `checkout_failed` на `git status --porcelain`
**после** `lock_down`:

```
fatal: detected dubious ownership in repository at '/var/lib/reviewer/runs/<run>/repo'
```

Наблюдения из контейнера worker (uid 10001):

- до `lock_down` — `git status` rc=0, `repo` uid 10001;
- после `lock_down` — `os.stat(repo_dir).st_uid == 0` (Docker Desktop bind
  mount «меняет» владельца каталога при chmod), `.git` остаётся uid 10001;
- git 2.35+ считает репозиторий чужим и падает с rc=128, если путь не указан
  в `safe.directory`.

Проверено вручную: `safe.directory` для **точного** пути run-репозитория,
переданный через env, возвращает rc=0, PAT-заголовок через
`GIT_CONFIG_COUNT/KEY_0/VALUE_0 = http.extraheader` продолжает работать.

## 2. Изменения

Все пути — относительно `reviewer/`, кроме отчёта.

| Файл | Назначение |
|---|---|
| `app/checkout.py` | `_git_env()` собирает список config-записей: `safe.directory = str(paths.repo_dir)` всегда, `http.extraheader` — только при PAT; `GIT_CONFIG_COUNT` = числу записей; docstring объясняет bind mount и границу доверия |
| `tests/test_checkout.py` | 4 новых теста (env без/с PAT, точный путь, регрессия «чужой владелец»); ассерт, что `safe.directory` не попадает в `.git/config` |
| `README.md` | Пункт в «Checkout (spec §9.1)»: `safe.directory` только для своего run-репозитория через env, почему (bind mount ownership, не глобальный config) |

### 2.1. `_git_env` (app/checkout.py)

- `config_entries` — упорядоченный список пар `(key, value)`:
  1. `safe.directory` → `str(paths.repo_dir)` (абсолютный путь конкретного
     run-репозитория, не `RUN_ROOT`);
  2. `http.extraheader` → `AUTHORIZATION: basic <base64>` только если PAT задан.
- `GIT_CONFIG_COUNT = len(config_entries)`; ключи/значения пишутся в
  `GIT_CONFIG_KEY_<i>`/`GIT_CONFIG_VALUE_<i>`.
- Без PAT ровно одна запись (`COUNT=1`), с PAT — две (`COUNT=2`).
- `safe.directory=*` не используется, `.git/config`, system и global config не
  пишутся: всё идёт через `GIT_CONFIG_*` env, как раньше с PAT.
- Комментарий в коде фиксирует причину (owner каталога может измениться после
  chmod на bind mount) и границу доверия (worker — единственный писатель под
  `RUN_ROOT` и сам создал этот репозиторий).

### 2.2. Все вызовы git получают env

Проверено: единственные места запуска git в компоненте C — `CheckoutManager`.
`prepare` (init/config/remote/fetch/checkout/remote remove), `_assert_clean`,
`status_porcelain`, `rev_parse_head`, `local_diff` (все шаги) вызывают
`_run_git(..., env=...)`, где env получен из `_git_env(paths)`. Отдельный
`_assert_clean(paths, env=env)` использует env из `prepare`. Правок не
потребовалось — все точки уже идут через `_git_env`.

`app/dry_run.py` запускает git только на **временных локальных fixture/чужих
репозиториях** (создание fixture, `git diff` по пользовательскому репозиторию),
не на run-каталоге worker-а; его env не содержит `safe.directory` и это
корректно — вне поручения не менялось.

## 3. Тесты

`tests/test_checkout.py`:

- `test_git_env_declares_safe_directory_without_pat` — `COUNT=1`, единственная
  пара `("safe.directory", str(repo_dir))`, путь абсолютный, не `RUN_ROOT`, без
  `*`, нет `KEY_1/VALUE_1`.
- `test_git_env_keeps_pat_header_and_safe_directory` — `COUNT=2`, пары
  `("safe.directory", repo_dir)` и `("http.extraheader", "AUTHORIZATION: basic
  <b64>")`, нет `*`, нет лишнего индекса 2.
- `test_git_env_safe_directory_is_exact_run_repo_not_run_root` — два разных run
  дают разные значения; каждый — `run_dir/repo`, не `RUN_ROOT`; путь
  абсолютный.
- `test_status_and_rev_parse_survive_foreign_repo_owner` — регрессия:
  - `_ForeignOwnerCheckoutManager` добавляет `GIT_TEST_ASSUME_DIFFERENT_OWNER=1`
    (встроенный hook git, воспроизводит «dubious ownership» без root/chown);
  - при недоступном/игнорируемом hook тест `skip`-ается с явной причиной
    (проверка через `git init` + `git status` в probe-каталоге);
  - сначала `prepare` + `lock_down`, затем контрольный `git status` без записи
    `safe.directory` → non-zero rc и `dubious ownership` в stderr;
  - `status_porcelain` и `rev_parse_head` через `_git_env` → успех, HEAD
    совпадает; `st_uid(repo_dir) == euid` (тест не меняет владельца).
- `test_checkout_does_not_persist_pat` дополнен ассертом: `safe.directory` не
  попадает в `.git/config` (остаётся только в env).

## 4. Команды и результаты

```
cd reviewer
uv run pytest -q tests/test_checkout.py
  28 passed

env TEST_DATABASE_URL=postgresql+asyncpg://reviewer:test-only@127.0.0.1:55433/reviewer_test uv run pytest -q
  903 passed, 1 warning

env -u TEST_DATABASE_URL uv run pytest -q
  738 passed, 165 skipped, 1 warning

uv run ruff check .                         All checks passed!
uv run ruff format --check .                76 files already formatted
uv run mypy app tests                       Success: no issues found in 66 source files
uv lock --check                             Resolved 44 packages
```

Дополнительный ручной прогон (локальный git 2.54, dummy PAT, tmp-каталог, без
сети и без секретов): `prepare` → `lock_down` → `status_porcelain` = `""`,
`local_diff` = 296 байт с `new_module.py`, `rev_parse_head` совпал,
`cleanup` удалил run-каталог. Отдельно подтверждён контрольный сценарий:
`git status` с `GIT_TEST_ASSUME_DIFFERENT_OWNER=1` без `safe.directory` даёт
rc=128, с записью `safe.directory=<repo>` — rc=0.

## 5. Evidence

- `reviewer/app/checkout.py:610-651` — `_git_env` с двумя config-записями и
  комментарием.
- `reviewer/tests/test_checkout.py:469-600` — новые тесты.
- `reviewer/README.md` — пункт про `safe.directory` в «Checkout (spec §9.1)».
- Логи прогонов выше (pytest/ruff/mypy/uv lock).

## 6. Риски и открытые вопросы

- `GIT_TEST_ASSUME_DIFFERENT_OWNER` — тестовый hook git; если сборка git его не
  поддерживает, регрессионный тест `skip`-ается (в текущем окружении
  отрабатывает). В CI на Linux-образе с git ≥ 2.35 hook присутствует.
- Настоящий live-прогон после фикса не выполнялся (D-112: без реальных
  секретов и GitHub-вызовов). Проверка на реальном bind mount остаётся за
  live T-10; риск низкий: механизм идентичен проверенному вручную.
- `safe.directory` привязан к абсолютному пути конкретного run; при
  переиспользовании каталога другим uid доверие ограничено этим run-каталогом,
  который worker удаляет в cleanup.
- `app/dry_run.py` намеренно не тронут (не работает с run-каталогом worker-а).

## 7. Готовность

`READY_FOR_VERIFICATION`.
