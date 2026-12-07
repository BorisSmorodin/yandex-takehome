# T-13 — readability-чек-лист на dry-run fixture-репозиториях (D-135)

Статус: filled (fixture-level)
Дата: 2026-12-07
Роль: implementer
Область: только dry-run fixtures, без live-вызовов GitHub/Alfagen (D-122, D-135).

## 1. Как воспроизвести

```sh
cd reviewer
PYTHONPATH=. uv run python -m app.dry_run \
  --final-text tests/fixtures/readability/<scenario>.txt \
  --pr-title "…" --pr-body "…" \
  --artifact-dir /tmp/t13-<scenario> --keep-run-dir
```

Язык берётся только из `--pr-title`/`--pr-body` (spec §6.4). Без этих опций
dry-run подставляет `DRY_RUN_PR_TITLE="Local dry-run fixture"` и пустое тело,
поэтому `auto` разрешается в `DEFAULT_REVIEW_LANGUAGE` (**`en`**). Русский язык
воспроизводится только явным русским текстом PR, например:

```sh
--pr-title "Локальная проверка" \
--pr-body "Изменение небольшое: обновлено значение и добавлен модуль."
```

Тот же текст, переданный явно, даёт `"review_language": "ru"` в
`input/task.json` (проверено на CLI, см. §3).

`<scenario>.txt` содержит плейсхолдер `__HEAD_SHA__`: фикстура генерирует
случайный head SHA на каждый прогон, поэтому перед подачей текст подставляется.
Готовые сценарии перечислены ниже и проверяются тестами
`tests/test_dry_run.py::test_readability_fixtures_pass_validation`,
`::test_inline_limit_fixture_keeps_the_highest_severity_findings`,
`::test_many_findings_fixture_is_truncated_by_the_inline_cap`,
`::test_auto_language_uses_the_synthetic_pr_text`.

Общий прогон-сводка (все 5 сценариев, один скрипт поверх `run_dry_run`)
зафиксирован в §3; статус всех: `status=skipped reason=dry_run`,
`output_safety.blocked=false`, `redacted_count=0`, `repair_attempted=false`.

## 2. Что проверялось и почему

| # | Сценарий | Что проверялось | Ожидание | Факт |
|---|---|---|---|---|
| a | ru-ревью (`ru_review.txt`, `--pr-body` на русском) | `task.json.review_language=ru` при `REVIEW_LANGUAGE=auto`; summary и message на русском проходят schema и output scan | язык `ru`; 1 finding; `review_complete=true`; блоков нет | `language=ru`; `kept=1`; summary 199 символов; message 101 символ; `blocked=false` |
| b | en-ревью (`en_review.txt`, английский fixture-текст) | `auto` + английский PR → `DEFAULT_REVIEW_LANGUAGE` (`en`) | язык `en`; 1 finding; `review_complete=true` | `language=en`; `kept=1`; summary 187; message 106; `blocked=false` |
| c | empty findings (`empty_review.txt`, `--pr-body` на русском: «Изменение небольшое…») | `findings=[]` валиден; review = summary-only, `review_complete=true`; при `auto` русский PR-текст даёт `ru` | 0 findings; `review_complete=true`; `incomplete_reason=null`; summary несёт «замечаний нет» | `received=0 kept=0`; `review_complete=true`; `incomplete_reason=null`; summary 139 символов (ru) |
| d | caps truncation (`many_findings.txt`, `MAX_FINDINGS=4`, `MAX_INLINE_FINDINGS=3`) | сортировка по severity, отбрасывание низших, `incomplete_reason` по приоритету | 5 findings → 3; `dropped_by_findings_cap=1`, `dropped_by_inline_cap=1`; `incomplete_reason=findings_truncated`; порядок critical→major→minor | ровно так; оставлены `critical` (line 2), `major` (line 3), `minor` (src/new_module.py:1) |
| e | inline limits (`inline_limit.txt`, `MAX_FINDINGS=3`, `MAX_INLINE_FINDINGS=2`) | при равенстве findings-cap inline-cap режет по severity и ставит `inline_limit` | 3 → 2; `dropped_by_inline_cap=1`; `incomplete_reason=inline_limit`; сохранены `major`, `minor`; `nit` отброшен | ровно так |

Дополнительно в этом же чек-листе проверены (тестами, не только прогоном):

- текстовые caps из env реально урезают (`MAX_SUMMARY_CHARS=10` →
  `review_schema_invalid`, repair attempted; `MAX_SUMMARY_CHARS=123` → значение
  в `task.json.caps`);
- publisher-guard читает те же значения (`MAX_SUMMARY_CHARS=20`,
  `MAX_FINDING_MESSAGE_CHARS=20`, `MAX_FINDING_TITLE_CHARS=20` →
  `publication_invalid`, POST не выполняется);
- дефолтные caps поведение не меняют (fixture-ревью проходит).

## 3. Факт (машинная сводка прогонов)

| Сценарий | language | caps (findings/inline/summary) | received → kept | dropped (findings/inline) | incomplete_reason |
|---|---|---|---|---|---|
| a-ru | `ru` | 40/25/8000 | 1 → 1 | 0/0 | — |
| b-en | `en` | 40/25/8000 | 1 → 1 | 0/0 | — |
| c-empty | `ru` (с русским `--pr-body`; без него — `en`) | 40/25/8000 | 0 → 0 | 0/0 | — |
| d-caps | `en` | 4/3/250 | 5 → 3 | 1/1 | `findings_truncated` |
| e-inline | `en` | 3/2/8000 | 3 → 2 | 0/1 | `inline_limit` |

Источник колонки `language` — `input/task.json` соответствующего прогона
(`review_language`), а не текст summary. Для c-empty на CLI подтверждено:
русский `--pr-body` → `ru`, дефолтный dry-run текст → `en`.

## 4. Ограничения

- Это fixture-уровень: проверяется контракт C (язык, caps, сортировка,
  empty/partial, output scan) на детерминированных ответах B, а не качество
  живого текста модели.
- Живая ручная оценка читаемости (реальные PR, реальный B) переносится в T-19
  по D-135; этот чек-лист её не заменяет.
- Сценарий «caps» использует уменьшенные лимиты через env: цель — доказать,
  что настройки доходят до валидации, а не воспроизвести прод-значения 40/25.
