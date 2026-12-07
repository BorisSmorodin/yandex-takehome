# T-20 — провайдер-абстракция без алиасов (D-163) + откат egress (D-162)

Статус: `READY_FOR_VERIFICATION`
Дата: 2026-12-07.
Границы: только `reviewer/` + этот отчёт. `.env`/`reviewer/containers/.env` не
читались; `docker compose config` не выводился (только разбор YAML); live-вызовов
к GitHub/Alfagen не было; секреты не печатались/не грепались/не
интерполировались. Мутации — в рабочем дереве только по явно разрешённым путям.
Коммитов нет. **Spec не тронут** (правит planner).

Решение уточнено по ходу: **полный переезд без алиасов** — `ALFAGEN_*` больше не
читаются как fallback, остаются только `PROVIDER_*`; `ALFAGEN_*` в B → fail closed.

## 1. Провайдер-абстракция (D-163)

### `app/config.py`
- Удалены `opencode_model` (поле), `alfagen_base_url`, `alfagen_api_key` и их
  валидаторы.
- Добавлены: `provider_name` (`PROVIDER_NAME`, default `alfagen`, валидируется
  как plain identifier), `provider_base_url` (`PROVIDER_BASE_URL`, absolute
  http(s)), `provider_api_key` (`SecretStr`, `PROVIDER_API_KEY`),
  `provider_model` (`PROVIDER_MODEL`, default `VIP-EVC-DeepSeek-V4.1-Flash`,
  валидируется как plain model name).
- Property `opencode_model` → `f"{provider_name}/{provider_model}"`;
  `provider_configured` (URL+непустой ключ) — единая точка «настроен».
- `ALFAGEN_*` полностью игнорируются (тест
  `test_legacy_alfagen_env_is_no_longer_read_as_a_provider_alias`).

### `app/runner.py`
- Preflight требует `PROVIDER_BASE_URL`/`PROVIDER_API_KEY`; env B — ровно
  `PROVIDER_NAME`/`PROVIDER_MODEL`/`PROVIDER_BASE_URL`/`PROVIDER_API_KEY`
  (+ `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` при CA). PAT/DB/webhook в B не
  попадают.
- `_secret_values` скрабит `provider_api_key`/`provider_base_url`.
- `model=` в логах теперь `settings.opencode_model` (derived).

### `containers/b-entrypoint.sh` + `b-env.sh`
- `b-env.sh` определяет `b_require_provider_env` (проверяет 4 `PROVIDER_*`, не
  печатая значения); entrypoint вызывает её.
- Guard `GITHUB_PAT/GITHUB_TOKEN/GH_TOKEN/DATABASE_URL/GITHUB_WEBHOOK_SECRET`
  сохранён и **дополнен** `ALFAGEN_BASE_URL ALFAGEN_API_KEY` → fail closed.
- `--model "${PROVIDER_NAME}/${PROVIDER_MODEL}"`.

### `agent/opencode.jsonc` — как решён вопрос env-подстановки
Провайдер generic: `"model": "{env:PROVIDER_NAME}/{env:PROVIDER_MODEL}"`, ключ
`providers` = `"{env:PROVIDER_NAME}"`, `models` = `"{env:PROVIDER_MODEL}"`,
`settings.baseURL` = `"{env:PROVIDER_BASE_URL}"`, `env: ["PROVIDER_API_KEY"]`,
policy allow = `{env:PROVIDER_NAME}`. Проверено на локальном OpenCode 2.4.2
(`opencode --standalone debug config`): все четыре места подставляются
(`providerID: acme`, `model: acme-chat-1`, `baseURL` из env, allow `acme`).
Генерация конфига в entrypoint **не понадобилась**.

### Compose / env / README
- `containers/compose.yaml`: `OPENCODE_MODEL` и `ALFAGEN_*` заменены на
  `PROVIDER_NAME/BASE_URL/API_KEY/MODEL` у `worker`; комментарий egress обновлён.
- `reviewer/.env.example`, `reviewer/containers/.env.example`: `PROVIDER_*`.
- `README.md`: таблица секретов, разделы B/runner, troubleshooting, «Провайдер:
  как сменить (3 шага)» + ограничения (OpenAI-compatible, pinned model, fallback
  off). `containers/README.md`, `agent/README.md`, `containers/Dockerfile.b` —
  согласованы.

## 2. Откат egress (D-162)

### Удалено
- `app/docker_client.py`: класс `DockerNetworkConfigError`, `_network_is_internal`,
  `_require_internal`; `ensure_network` больше не передаёт `internal=True` и не
  проверяет `Internal`. Создаёт/принимает обычную выделенную `bridge`-сеть
  (`driver="bridge"`, `check_duplicate=True`), race перечитывает сеть. Остались:
  имя не `bridge/host/none`, не `*_default` (валидатор `B_PROVIDER_NETWORK` в
  config), сеть существует/создаётся.
- `app/runner.py`: обработчик `DockerNetworkConfigError` →
  `runner_network_insecure` удалён. Любая ошибка `ensure_network` →
  `runner_network_unavailable` (`DOCKER`, `retryable=True`); B не создаётся.

### Тесты обновлены (не ослаблены, политика D-162)
- `test_docker_client.py`: `internal` больше не требуется (assert
  `"internal" not in create kwargs`), существующая non-internal сеть принимается,
  daemon-ignore-internal принимается, race принимается; удалены 3 fail-closed
  теста на `Internal=false`.
- `test_security_isolation.py`: egress-тест переформулирован — сеть выделенная
  (не host/bridge/default), B только в ней, control-network недоступна; live
  manual-probe теперь проверяет bridge-сеть и набор сетей контейнера (не
  default-route).
- `test_runner.py`: `test_insecure_provider_network_fails_closed_without_retry`
  удалён; добавлен `test_runner_attaches_b_to_a_plain_dedicated_bridge`,
  `test_provider_switch_changes_b_environment_and_model`,
  `test_provider_api_key_is_not_logged`.

### Новые/обновлённые тесты провайдера
- `test_config.py`: derived `opencode_model`, default ref, отсутствие
  fallback-полей, `provider_configured`, невалидные `PROVIDER_BASE_URL`/NAME/
  MODEL.
- `test_b_container.py`: `ALFAGEN_BASE_URL`/`ALFAGEN_API_KEY` в B → fail closed
  (guard), все 4 `PROVIDER_*` обязательны, `--model "${PROVIDER_NAME}/${PROVIDER_MODEL}"`,
  `.env.example` содержит `PROVIDER_*`.
- `test_agent_config.py`: generic-провайдер на `{env:...}`, policy allow =
  `{env:PROVIDER_NAME}`.

## 3. Прогоны

| Команда | Результат |
|---|---|
| `TEST_DATABASE_URL=…55433… uv run pytest -q` | **1344 passed**, 1 deselected |
| `env -u TEST_DATABASE_URL uv run pytest -q` | **1118 passed, 226 skipped** (DB-интеграция) |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 98 files already formatted |
| `uv run mypy app tests` | Success: no issues in 87 files |
| `uv lock --check` | Resolved 44 packages |

`ALFAGEN_` в `reviewer/` остаётся только как guard/исторический текст:
`b-entrypoint.sh` (guard-список), `test_b_container.py` (тест guard),
`test_config.py` (тест «алиас игнорируется»), `containers/README.md`
(описание guard). Рабочей конфигурации `ALFAGEN_*` нет.

## 3a. Исправления findings verifier (D-166/D-167)

### MAJOR (D-166) — guard в B классифицируется как `runner_config_invalid`

- `app/runner.py`: добавлена константа `ENTRYPOINT_GUARD_MARKER =
  "refusing to start B:"` (стабильный префикс всех fail-closed сообщений
  `containers/b-entrypoint.sh`) и `_is_entrypoint_guard_failure(stderr)`.
  Проверка встроена **до** общей non-zero exit-классификации: если B вышел
  с ненулевым кодом и в stderr есть маркер — результат `runner_config_invalid`
  / `RunnerErrorKind.CONFIG` / `retryable=False`. Покрывает **все** переменные
  guard-а (C-секреты, `ALFAGEN_*`, inline `OPENCODE_CONFIG*`, отсутствующий
  product config, нечитаемый CA) — это одна ошибка конфигурации.
- Тесты: `test_entrypoint_guard_failure_is_a_config_error_without_retry`
  (параметризован по `ALFAGEN_BASE_URL`, `ALFAGEN_API_KEY`, `GITHUB_PAT`,
  `DATABASE_URL`) → `runner_config_invalid`, `CONFIG`, `retryable=False`,
  контейнер создан/стартован ровно один раз; `test_guard_marker_is_recognized_only_on_nonzero_exit`
  (успешный run со словом маркера в stderr не ломается). `test_b_container.py`
  проверяет, что entrypoint печатает ровно `RUNNER_GUARD_MARKER` (тот же
  импортированный из `app.runner` символ).
- **Mutation evidence:** в копии дерева вне репозитория (D-151) заменил условие
  на `if exit_code != 0 and False:` — 4 теста guard упали с
  `assert 'opencode_exit' == 'runner_config_invalid'` (1 прошёл — тест
  «маркер на успешном exit»), затем копия удалена.

### MINOR (D-167)

- `provider_name` добавлен в `observability.LOGGABLE_FIELDS` и в события с
  `model`: `runner_started`/`runner_finished` (`app/runner.py`) и
  `run_started` (`app/executor.py`). Тест:
  `test_observability.py::test_fields_are_allowlisted` (allowlist) и
  `test_observability_events.py::test_executor_emits_canonical_events_with_run_fields`
  (`provider_name`/`model` в JSON).
- `README.md` («Безопасность») и `containers/README.md` (митигации B) —
  «egress только к provider» заменено на фактическую модель D-162 (dedicated
  bridge, control-network недоступна, egress наружу не ограничен, риск принят).
- Докстринг `config.provider_configured` приведён к факту: preflight им не
  пользуется (он проверяет конкретные `provider_base_url`/`provider_api_key`),
  предикат — удобство для тестов/вызывающих.

## 4. Риски / открытые вопросы
- Остаточный egress-риск принят D-162 и документирован в README/containers
  README: компрометация рантайма B + сетевой клиент = egress наружу.
- Валидатор `provider_model` допускает `._:-`, но не `/` — модели с `/` в имени
  (некоторые провайдеры) потребуют расширения; текущее имя Alfagen совместимо.
- Spec §11.2/§14 и decision-log правятся planner/оркестратором; код и README
  уже отражают D-162/D-163.

## 5. Следующий шаг
Передать на независимую проверку (`verifier`): diff `reviewer/`, прогоны выше,
проверка, что `opencode.jsonc` не содержит литералов endpoint/секретов и что
guard `ALFAGEN_*` действительно fail closed.

## 6. Как продолжить с чистого листа
`config.py` — единственный источник provider-настроек; `runner._preflight`
строит env B; `b-entrypoint.sh` собирает `--model`; `opencode.jsonc` — generic
провайдер на `{env:...}`; `docker_client.ensure_network` — plain bridge;
egress-тесты в `test_docker_client.py`/`test_security_isolation.py`.
