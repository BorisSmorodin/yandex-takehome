# T-19-fixes — исправления перед live-приёмкой W3 (F-A…F-D)

Статус: `READY_FOR_VERIFICATION`
Волна: W3 (приёмка T-19). Основание: D-160/D-161 (карта покрытия AC/FR).
Дата: 2026-12-07.
Границы: `reviewer/` + этот отчёт. `.env`/`reviewer/containers/.env` не
читались, `docker compose config` не выводился, live-вызовов к GitHub/Alfagen не
было, секреты не печатались/не грепались/не интерполировались. Мутации — только
в копии дерева вне репозитория (D-151). Коммитов нет.

## 1. F-A MAJOR — AC-12: `diff_too_large` больше не терминальный fail

### 1.1. Как решён AC-12

Оба пути AC-12 (cap в GitHub-клиенте и сигнал от B) теперь дают **partial
review**, а не `failed`.

**Путь 1 — diff > 20 MB (`GitHubResponseError("diff_too_large")`).**
B не запускается вообще. C формирует детерминированный partial review и
публикует его обычным publisher-путём (output safety → check-then-create →
retry-бюджет → сохранение `review.id`).

- `app/worker.py` (`_prepare_and_execute`): вызов
  `get_pull_request_diff` обёрнут в `try/except GitHubResponseError`; при
  `code == diff_too_large` (`IncompleteReason.DIFF_TOO_LARGE`) выставляется
  `partial_reason`, логируется `worker_diff_too_large` (без diff/тела),
  `list_review_comments` не вызывается (B не нужен контекст). Любой другой
  `GitHubResponseError` пробрасывается и по-прежнему даёт `_fail`
  (`github_bad_response` и т.п.).
- `app/worker.py` (`_begin_publication_only`): run переводится сразу в
  `publishing`; `runs.started_at` **остаётся NULL** — прогон не дошёл до B и по
  spec §4.7/D-088 не расходует дневной лимит.
- `app/executor.py` (`_publish_partial_review`): собирает `ReviewJson`
  (`findings=()`, `review_complete=false`,
  `incomplete_reason=diff_too_large`, `event=COMMENT`,
  `suspected_injection=false`), проверяет наличие publisher и дедлайн, затем
  вызывает тот же `_publish_with_retry` → `_from_publication`. Отдельного
  GitHub-кода нет: всё через `Publisher`, поэтому output safety,
  check-then-create и `existing_review` работают как для обычного review.

**Текст summary (нейтральный, без выдуманного содержания кода).** Язык берётся
из `task.json` (`review_language`, D-130), fallback — `en`:

- `en`: «This change was not reviewed: the diff is larger than the analysis
  limit. No findings are included because the code was not analysed, and the
  absence of comments here does not mean the change is fine. Split the change
  into smaller parts or request a manual review.»
- `ru`: «Это изменение не проверено: diff превышает лимит для анализа.
  Замечаний нет, потому что код не анализировался, и отсутствие комментариев
  не означает, что изменение безопасно. Разбейте изменение на части или
  запросите ручную проверку.»

Оба текста прогнаны через реальный `OutputSafety.scan`: `blocked=False`,
`redacted_count=0`, текст не изменяется. Summary не упоминает файлы/строки и не
утверждает, что код проверен.

**Путь 2 — B сам вернул `incomplete_reason=diff_too_large`.**
Код не менялся: валидация принимает такой JSON, publisher публикует partial
(`review_complete=false`, reason сохраняется, summary B не переписывается,
spec §8.5). Добавлены тесты (см. §5), путь подтверждён сквозным executor-тестом.

**Что осталось `failed`.** Только: B не вернул валидный JSON после repair;
превышен общий deadline (`run_timeout`); publisher не сконфигурирован;
`GitHubResponseError` с иным кодом. В dry-run `diff_too_large` по-прежнему
пробрасывается: dry-run строит diff локально и не публикует, поэтому partial
review там невозможен (fail closed, а не подмена артефакта).

### 1.2. Файлы F-A

- `reviewer/app/worker.py` — `RunContext.review_language` /
  `RunContext.partial_review_reason`, обработка `diff_too_large`,
  `_begin_publication_only`, `_task_review_language`.
- `reviewer/app/executor.py` — `_publish_partial_review`,
  `_PARTIAL_REVIEW_SUMMARIES`, `_partial_review_summary`, ветка в `execute`.

## 2. F-B MINOR — AC-2: лог отклонённого HMAC

`tests/test_webhook_api.py::test_invalid_signature_leaves_a_rejection_log_without_body_or_secret`:
через `caplog` проверяется, что при 401 `invalid_signature` остаётся запись
`log_event` с `event="failed"`, `error_code="invalid_signature"` и сообщением
`webhook_rejected ...`; при этом в логе нет тела PR (sentinel), заголовка
`X-Hub-Signature-256` и `WEBHOOK_SECRET`. Код `app/webhook.py` не менялся —
поведение уже было корректным, отсутствовал ассерт.

## 3. F-C MINOR — AC-10: 502-after-create сквозной

Фейковый GitHub-сервер в `tests/test_publisher.py` получил два режима:
`post_502_after_create` (POST «создаёт» review на сервере, но отвечает 502) и
`created_reviews`/`created_submitted_at` (созданный review виден в
`list_reviews`). Тесты:

- `test_502_after_create_finds_the_review_on_retry_without_duplicate` — первый
  `publish` → `RETRY`, второй → `PUBLISHED`, `existing_review=True`, на проводе
  **один** POST.
- `test_executor_502_after_create_finds_review_and_publishes` — через реальные
  `ReviewExecutor` + `Publisher`: `publication_attempts == 2`, POST один, B
  запускался один раз.
- `test_worker_502_after_create_publishes_run_without_duplicate` — сквозной
  worker-тест (PostgreSQL, реальные executor/publisher, фейковый сервер): run
  `published`, `review_id=777`, job `done`, у review нет дубля.

## 4. F-D MINOR — AC-21: human `CHANGES_REQUESTED`

- Поведенчески:
  `test_human_changes_requested_is_not_dismissed_and_only_comment_is_posted` —
  в `list_reviews` лежит human review в состоянии `CHANGES_REQUESTED`;
  публикуется ровно один POST с `event="COMMENT"`; в путях запросов нет
  `dismiss`/`approve`/`requested_reviewers`; объект human review не изменён.
- Структурно:
  `test_publisher_source_never_dismisses_or_requests_changes` — сканирует
  `reviewer/app/*.py` и падает, если встретит `dismiss`, `REQUEST_CHANGES` или
  `"APPROVE"`. Код приложения не менялся (dismiss/approve в нём отсутствуют).

## 5. Тесты: что добавлено/обновлено

Добавлено 15 тестов (было 1311 passed → стало 1326 passed, 1 deselected):

- `tests/test_executor.py` (+5): partial review без B (en), язык `ru`,
  fail-closed без publisher, регрессия обычного diff, B-сигнал
  `diff_too_large` сквозь реальные валидацию/publisher.
- `tests/test_worker.py` (+2): `diff_too_large` → `published` +
  `review_complete=false` + `started_at IS NULL` + `worker_diff_too_large` в
  логе без diff/секретов; иной `GitHubResponseError` по-прежнему `failed`.
- `tests/test_publisher.py` (+7): 502-after-create на уровне publisher,
  executor и worker; B-сигнал `diff_too_large`; human `CHANGES_REQUESTED`
  (поведение + структурная проверка `app/`).
- `tests/test_webhook_api.py` (+1): лог отклонённого HMAC.

Доработка тестовых двойников (D-138: фейк повторяет реальную форму):

- `FakeCheckout.write_inputs` теперь пишет `task.json`/`pr.json`/
  `comments.json`/`diff.patch` на диск, как `CheckoutManager`; иначе реальный
  executor не прочитал бы inputs и тест шёл бы «через соседний путь» (D-149).
- `FakeGitHub` получил отдельный `diff_error`, чтобы падение diff-эндпоинта не
  путалось с падением `get_pull_request`.

Существующие тесты не ослаблены и не отключены.

## 6. Проверки

| Команда | Результат |
|---|---|
| `TEST_DATABASE_URL=postgresql+asyncpg://reviewer:test-only@127.0.0.1:55433/reviewer_test uv run pytest -q` | `1326 passed, 1 deselected` (97.7 s) |
| `env -u TEST_DATABASE_URL uv run pytest -q` | `1100 passed, 226 skipped, 1 deselected` |
| `uv run ruff check .` | `All checks passed!` |
| `uv run ruff format --check .` | `98 files already formatted` |
| `uv run mypy app tests` | `Success: no issues found in 87 source files` |
| `uv lock --check` | `Resolved 44 packages` |

Расхождение с baseline W2 (1311/1) объясняется 15 новыми тестами: 1311 + 15 =
1326; ни один прежний тест не удалён и не переведён в skip.

**Мутация F-A.** В копии дерева вне репозитория
(`mktemp -d .../opencode/f-a-mut.*`) в `app/worker.py` блок
`except GitHubResponseError` возвращён к `raise exc` (поведение «терминальный
fail»). Результат:
`tests/test_worker.py::test_diff_too_large_publishes_partial_review_and_skips_b`
падает (`run finished status=failed reason=diff_too_large` вместо `published`).
После восстановления — `2 passed`. Копия удалена, рабочее дерево не мутировалось.

## 7. Риски и открытые вопросы

- **R-1 (низкий).** `diff_too_large` теперь публикует review без B. Значит,
  «нет замечаний» может быть ошибочно прочитано как «всё хорошо»; снижено
  явным текстом summary и `review_complete=false`. Требуется живая проверка
  отображения на реальном PR (T-19-D, AC-12 live-часть).
- **R-2 (низкий).** `_begin_publication_only` оставляет `runs.started_at=NULL`;
  Это осознанно (не расходует дневной лимит), но требует подтверждения
  аудитом AC-25 на живом прогоне.
- **Q-1.** Порог 20 MB остаётся константой `MAX_PULL_REQUEST_DIFF_BYTES`
  (spec/поведение не менялись). Если B имеет меньший фактический контекст,
  расхождение закроется сигналом B (`partial_analysis`/`diff_too_large`), а не
  новым конфигом — расширение конфигурации не входило в поручение.
- Вне зоны: live-вызовы, spec/process-документы, `state.yaml`, decision log.

## 8. Следующий шаг

Verifier: проверить diff `reviewer/` + этот отчёт против AC-2/AC-10/AC-12/AC-21,
повторить прогоны §6 и мутацию §6, затем — live-часть T-19-D.
