# T-20 — проверка D-163 (providers) + D-162 (egress rollback)

## Вердикт: `APPROVE` (раунд 2)

Раунд 1 был `BLOCKED` по инциденту D-122 (grep по `reviewer/containers` задел
git-ignored `.env` и вывел `GITHUB_PAT`). D-165 подтвердил: PAT не в репозитории;
**требование сохраняется — ротировать `GITHUB_PAT`** (B-9, D-126) до live-приёмки
W3 (операционное, не дефект кода T-20). С раунда 2 grep только по `git ls-files`.

## Раунд 1: подтверждено по коду

- **D-163:** рабочей `ALFAGEN_*` нет (только guard `b-entrypoint.sh:24` и тесты);
  `opencode_model == {NAME}/{MODEL}`, смена меняет ref; `ALFAGEN_*` игнорируются;
  невалидные `NAME/MODEL/BASE_URL` отвергаются; нет base_url/key →
  `runner_config_invalid`. `{env:…}` подставляется (локальный `opencode debug`).
- **env B:** ровно 4 `PROVIDER_*` (+TLS при CA); нет PAT/DB/webhook.
- **D-162:** `DockerNetworkConfigError`/`_require_internal`/`runner_network_insecure`
  удалены; `ensure_network` создаёт plain `bridge`, сбой →
  `runner_network_unavailable` (DOCKER, retryable).

## Раунд 2 (2026-12-07): D-166 / D-167 закрыты

**D-166 (MAJOR).** `ENTRYPOINT_GUARD_MARKER` + `_is_entrypoint_guard_failure`
(`runner.py:100-113,632-645`) вызывается до generic non-zero exit
(`runner.py:910-929`) → `runner_config_invalid`/`CONFIG`/`retryable=False`; покрыты
все guard-переменные (C-секреты, `ALFAGEN_*`, `OPENCODE_CONFIG*`, config, CA); тест
параметризован `ALFAGEN_*/GITHUB_PAT/DATABASE_URL`, граница exit≠0 —
`test_guard_marker_is_recognized_only_on_nonzero_exit`. Мутации (копия вне репо):
отключить распознавание → 4 теста падают; убрать `exit_code != 0` → граничный.
**D-167 (MINOR/NIT).** `provider_name` в `LOGGABLE_FIELDS` (`observability.py:93`)
эмитится в `run_started` (`executor.py:172`), `runner_started/finished`
(`runner.py:282,996`), тест `test_observability_events.py:166`; README/containers
README — D-162; докстринг `provider_configured` (`config.py:398-404`) = факт.
**Секреты/регрессии.** `PROVIDER_API_KEY` не в argv/логах/`task.json`; `pytest`
(PG 55433) **1344 passed, 1 deselected**; ruff/format/mypy/lock зелёные; удалено
9 тестов — политико-обусловленные. Вне кода: `w3-acceptance.md` ещё требует
`internal=True`/sidecar (остаточный MINOR, передать planner).

## Ограничения

Не гонялись live E2E, `pytest -m manual` (1 deselected) и полный security-набор
T-18 сверх D-162-затронутых. `.env` не читался; grep — только по `git ls-files`.