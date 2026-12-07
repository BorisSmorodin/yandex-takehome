# T-19-fixes — verification (AC-12, AC-2, AC-10, AC-21)

2026-12-07, base `6bc5c22`. Проверял diff `reviewer/app/{executor,worker}.py` и тесты
`test_{executor,publisher,worker,webhook_api}.py`. Код не менял; `.env`/`compose config` не
читал, live-вызовов GitHub/Alfagen не было; мутации — в копиях дерева вне репозитория.
**Вердикт: NEEDS_WORK** — 4 AC доказаны (тесты+мутации), но два MAJOR мешают приёмке.

## Findings
- **MAJOR `executor.py:506` (+`:1106`).** При `diff_too_large` summary пишет **C**. Spec §8.5
  (`spec.md:926`), §6.5 (`:667`) и AC-12 (`:1492`) требуют «пояснение B; C не добавляет своё» и
  «B вернул partial». Изменение контракта без правки spec (§6.1). Фикс: обновить §8.5/§6.5/AC-12
  (или decision log) под «C не запускает B» либо вернуть текст в рамки spec.
- **MAJOR — изоляция дерева.** В `executor.py`/`worker.py` и ~20 файлах параллельно лежит чужой
  поток D-162/D-163 (egress, provider-абстракция, spec/tests). В 11:20 gate был `38 failed`, в
  11:56 зелёный; зелёный gate не атрибутируется этому фиксу. Фикс: закоммитить/заморозить именно
  4-AC diff до приёмки.
- **NIT `test_publisher.py:1566`.** Worker-тест AC-10 заводит свой `_PrepCheckout` вместо
  ужесточённого `FakeCheckout` (D-138) — риск дрейфа. Использовать `FakeCheckout`.
## Подтверждено
- AC-12: cap → `review_complete=false`/`diff_too_large`, `findings=()`, B не вызван, публикация
  через `_publish_with_retry`→`Publisher` (`test_executor.py:800,839,898`, `test_publisher.py:1484`,
  `test_worker.py:2681`); ru/en по `review_language`; `_fail` только нет-publisher/deadline/иной
  `GitHubResponseError` (`test_worker.py:2745`); `started_at IS NULL` → лимит не тратится.
- AC-2: 401 `invalid_signature` → `log_event(event=failed, error_code=invalid_signature)` без
  тела/подписи/секрета (`test_webhook_api.py:751`).
- AC-10: 502-after-create → `RETRY`, повтор находит review (`existing_review=True`), 1 POST, run
  `published` — через реальный `Publisher` (httpx.MockTransport) (`test_publisher.py:1336,1463,1566`).
- AC-21: human `CHANGES_REQUESTED` не dismiss/approve, только `COMMENT` (`:1526`); структурный
  guard `app/*.py` (`:1554`).
- Регрессии: удалённых тестов 0, T-13…T-18 целы, новые поля `RunContext` keyword-only.

## Прогоны (PostgreSQL 16)
- `pytest -q`: **1344 passed, 1 deselected** (15 — этот фикс; остальное — чужой поток; «1312» из
  поручения не подтверждается, отчёт implementer-а 1326 = 1311+15 на базе W2).
- `ruff check`/`format --check`/`mypy app tests`/`uv lock --check` — exit 0.
- Мутации (копии вне репо): `_fail` вместо partial, без `partial_reason`, всегда `en`, invent
  finding, `review_complete=True`, игнор existing review, `dismiss` в `app/`, секрет в summary,
  `started_at=now` — падают соответствующие тесты. Дерево не мутировалось.
## Ограничения
Смешанное дерево (1344), не чистый 4-AC diff; live T-19-D не выполнялся.
