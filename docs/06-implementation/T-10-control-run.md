# T-10 — контрольный прогон (W1 acceptance)

Статус: done
Дата: 2026-12-06
Задача: T-10 (повторная live-проверка после приёмки)

## 1. Цель

Подтвердить на свежем head SHA, что принятый T-10 работает как единый
конвейер: polling → queue → worker → B → validation → publication, с
корректным персистенсом и cleanup. Контрольный прогон выполнен по просьбе
пользователя перед закрытием W1.

## 2. Прогон

Head: `13902aa2db86923a0b8eea3537851837f475e570`
(пустой commit «Final control run for W1 acceptance», ветка
`live-review-probe`).

```text
15:18:22 poller  GET /pulls?... 200
15:18:22 poller  polling_job_enqueued pr=1 head_sha=13902aa... job=7d1b242e-... trigger=polling
15:18:22 worker  worker_claimed job=7d1b242e-... attempt=0
15:18:25 worker  executor_started run=0df9dbdf-... dry_run=False repair_attempts=0
15:19:45 worker  publication_created review_id=6211442827 inline=6 dropped=0 redacted=0
15:19:45 worker  executor_published review_id=6211442827 existing=False
15:19:45 worker  worker_run_finished status=published reason=published repair=False
15:19:24 poller  следующая итерация: 304 Not Modified, курсор не двигался
```

## 3. Результат

| Поле | Значение |
|---|---|
| run | `0df9dbdf-09b1-4cee-a7ce-22cab52c20c9` |
| статус | `published` |
| review | `6211442827` (`COMMENTED`, commit `13902aa`, 6 inline) |
| `published_at` | `2026-12-06 15:19:44+00` |
| `review_complete` | `true` |
| `error_code` | пусто |
| tokens | 18236 / 3681 |
| timings | checkout 1957 ms, opencode 75746 ms, publication 4033 ms |

Состояние после прогона:

```text
jobs: done=4 (failed=0)
pr_locks: 0
reviewer/runs: пусто
```

## 4. Качество ревью

Ревью нашло заложенные дефекты (`start + size - 1` при шаге `size`, потеря
элементов на границе, противоречие теста и docstring, отсутствие packaging/CI)
и **дополнительно** дефект, который не закладывался: guard проверяет только
`size < 1`, поэтому `2.5` проходит проверку и падает ниже. Ложных срабатываний
нет, все 6 inline-комментариев указывают на реальные строки диффа.

## 5. Вывод

Конвейер работает воспроизводимо: третий независимый head SHA прошёл тот же
путь без ручного вмешательства, персистенс и cleanup корректны.

W1 закрывается по функциональным критериям. Ротация `GITHUB_PAT` переведена в
технический долг по решению пользователя (D-126); PR #1 остаётся открытым как
стенд для последующих прогонов.
