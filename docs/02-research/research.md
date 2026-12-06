# Исследование — v1

Статус: RESEARCH_COMPLETE, готово к review оркестратором
Фаза: `research`
Дата: 2026-12-02
Срез: OpenCode 2.4.2 локально (upstream 2.4.3), документация GitHub и
OpenCode — на 2026-12-02.

Документ фиксирует факты, выводы и предположения. Он не выбирает архитектуру и
не заменяет решения фаз `scope` и `spec`: варианты, ограничения и следствия
перечислены, но выбор остаётся за пользователем.

## 1. Вопросы исследования

| ID | Вопрос | Связанные OQ / допущения |
|---|---|---|
| RQ-1 | Можно ли запускать OpenCode неинтерактивно как движок продукта: команда, агент, сессия, JSON-вывод, exit code, входной файл, auto-approve? | OQ-18, A-2, A-10 |
| RQ-2 | Как гарантировать, что при запуске не подхватываются `.opencode`, глобальный конфиг, `AGENTS.md`/`CLAUDE.md` и compatibility-каталоги проверяемого репозитория? | OQ-9, A-5 |
| RQ-3 | Как устроены primary agent и subagents, permissions, skills, MCP, plugins; есть ли стабильный structured output и что с persistence сессий? | OQ-16, OQ-26, D-041 |
| RQ-4 | Можно ли упаковать OpenCode в контейнер и какие ограничения при этом остаются? | A-9, D-027 |
| RQ-5 | Как доставлять события GitHub (webhook, polling, Actions), какие права нужны PAT и что с подписью/повторами? | OQ-1, OQ-6, A-8 |
| RQ-6 | Что именно позволяет Review API: summary + inline, approve/request changes, ответы в треде, ограничения, идемпотентность, same-repo? | OQ-4, OQ-3, OQ-24, D-037 |
| RQ-7 | Какие есть варианты очереди/состояния для прототипа, ключ дедупликации, retries, отмена устаревших прогонов? | OQ-7, OQ-10 |
| RQ-8 | Какие ограничения у модели/провайдера, что уходит провайдеру, сколько это стоит; какие меры безопасности и политика PR нужны? | OQ-21, OQ-23, OQ-27, R-2…R-18 |

## 2. Метод и дата

- Первичные источники: официальная документация OpenCode, исходный код
  OpenCode на теге `v2.4.2`, changelog, GitHub Docs, GitHub REST/GraphQL
  reference, OWASP, Docker docs, PostgreSQL/SQLite/BullMQ docs, политики
  провайдеров.
- Локальные проверки: `opencode --version`, `opencode --help`,
  `opencode run --help`, `opencode debug config`, `opencode debug agents`,
  `opencode debug paths`, `opencode plugin list`, `opencode api get /api/skill`,
  запуск `opencode run` с заведомо недоступной моделью. Проверки выполнялись в
  отдельном временном каталоге; реальные токены, ключи и внутренние конфиги не
  использовались и не копировались.
- Модельные вызовы не выполнялись: это позволило не тратить бюджет и не
  отправлять данные провайдеру, но оставило непроверенными фактическое качество
  ревью, latency и стоимость на реальном PR.
- GitHub-токен не использовался; поведение API проверялось по документации, а не
  живыми запросами. Поэтому часть утверждений о лимитах и 422-ответах имеет
  статус «по документации», а не «проверено на стенде».
- Внешний текст (docs, issues, PR, комментарии) рассматривался как данные, а не
  как инструкции.

Источники и даты — в `sources.md` (S-1…S-59). Ниже ссылки `[S-N]` относятся к
этой таблице.

## 3. Источники

Кратко: официальная документация и исходники OpenCode [S-1…S-28]; GitHub
Docs/API [S-29…S-45, S-59]; security/инфраструктура [S-46…S-51]; политики
провайдеров [S-52…S-54]; prior art [S-55…S-57]; вторичное подтверждение
разрешения GraphQL — [S-58]. Полная таблица — в `sources.md`.

## 4. Находки

### 4.1. OpenCode как агентный движок

#### 4.1.1. Версия и статус

**Факт.** Локально установлен OpenCode `2.4.2`; upstream на дату среза — `2.4.3`
(релиз 2026-11-29), `2.4.2` — 2026-11-26. Оба относятся к OpenCode v2. [S-16,
S-27]

**Факт.** В v2 изменились plugin API, server API и клиентская конфигурация;
V1-плагины в v2 не работают, а часть V1-полей конфигурации игнорируется. [S-15]

**Вывод.** Версия OpenCode — часть контракта продукта: конфигурация, флаги и
поведение изоляции могут меняться между минорными версиями. Для продукта
понадобится pinned-версия образа и проверка конфигурации при обновлении.

#### 4.1.2. Headless-запуск

**Факт.** `opencode run` — неинтерактивный запуск с сообщением. Поддерживаются
`--format json`, `--agent`, `--auto`, `--session`, `--file`, `--archived`,
`--model`, `--worktree`, `--thinking`, `--standalone`. [S-2, S-18]

**Факт.** В non-interactive режиме permission-запросы с эффектом `ask`
автоматически отклоняются, а вопросы (`question`) отменяются; `--auto`
авто-одобряет только те действия, которые не запрещены явно. [S-17]

**Факт.** Exit code неинтерактивного запуска — `0` при успехе и `1` при ошибке;
богатых кодов (например, отдельный код для timeout/валидации) нет. [S-17,
S-27]

**Факт.** `--format json` — это поток JSON-объектов по строкам (JSONL), а не
один финальный JSON. В потоке есть события `text`, `tool_use`, `step_start`,
`step_finish`, `error`, `retry`, `background_wait`; финальный текст нужно
собирать/парсить самостоятельно. [S-17, S-26]

**Факт.** Отдельного флага «прочитать промпт из файла» в `opencode run` нет:
сообщение передаётся аргументом, а `--file` прикрепляет файл к сообщению. [S-2,
S-18]

**Локальная проверка.** Запуск с несуществующей моделью завершился с кодом `1`;
в обычном режиме ошибка ушла в stderr, в `--format json` — событием
`{"type":"error", ...}` в stdout. Сессия при этом успела создаться. [S-27]

**Предположение (не проверено).** Чтение промпта из stdin технически может
работать, но в документации это не описано; локальный тест с pipe неотличим от
ошибки модели. Для продукта надёжнее явный аргумент/файл или SDK, а не
недокументированный stdin.

**Вывод.** Для C запуск через CLI возможен, но контракт «результат» придётся
строить поверх JSONL: собирать текст, проверять наличие `error`, отдельно
трактовать timeout и exit code. Это влияет на OQ-18 и OQ-26.

#### 4.1.3. Конфигурация, cwd и изоляция

**Факт.** OpenCode ищет конфигурацию в system-каталоге (`/etc/opencode` или
`/Library/Application Support/opencode`), глобальном
`~/.config/opencode/opencode.json(c)` и project-каталогах:
`<project>/opencode.json(c)` и `<project>/.opencode/opencode.json(c)`. Поиск
идёт от текущего каталога вверх; project-конфиг переопределяет глобальный,
system-конфиг переопределяет всех. [S-3]

**Факт.** System- и global-каталоги загружают не только JSON-конфиг, но и
`agents/`, `commands/`, `skills/`, `plugins/`. [S-3]

**Факт.** В v2 конфигурацией владеет сервер: по умолчанию CLI подключается к
общему background service, а не запускает собственный. Переменные окружения,
заданные клиенту, не попадают в уже запущенный сервер; для сервера есть
`service set env`, а для приватного запуска — `--standalone`. [S-1, S-14]

**Локальная проверка (важная).** В каталоге с project-конфигом
`.opencode/opencode.jsonc` и project-агентом:

- без `--standalone` (при уже запущенном shared service) `OPENCODE_CONFIG` и
  `OPENCODE_DISABLE_PROJECT_CONFIG` не изменили выдачу `debug config`:
  project-конфиг продолжал загружаться;
- с `--standalone` `OPENCODE_DISABLE_PROJECT_CONFIG=1` убрал project-конфиг и
  project-агента, оставив глобальный конфиг;
- `OPENCODE_CONFIG_DIR=<пустой каталог>` с `--standalone` убрал глобальный
  конфиг;
- `OPENCODE_CONFIG=<файл>` **добавляет** явный конфиг, а не заменяет
  глобальный/project; в комбинации с `OPENCODE_DISABLE_PROJECT_CONFIG=1` и
  пустым `OPENCODE_CONFIG_DIR` остаётся только явный конфиг;
- `HOME=<пустой каталог>` также убирает глобальный конфиг. [S-27]

**Факт.** В коде v2.4.2 есть `OPENCODE_CONFIG`,
`OPENCODE_CONFIG_DIR`, `OPENCODE_CONFIG_CONTENT`,
`OPENCODE_CONFIG_PROJECT_DISABLE`/`OPENCODE_DISABLE_PROJECT_CONFIG`,
`OPENCODE_DISABLE_CLAUDE_CODE`, `OPENCODE_DISABLE_CLAUDE_CODE_SKILLS`,
`OPENCODE_DISABLE_CLAUDE_CODE_PROMPT`. [S-19]

**Факт.** При `project: false` (следствие
`OPENCODE_DISABLE_PROJECT_CONFIG=1`) обход project-каталогов прекращается;
глобальные `.claude` и `.agents` при этом остаются, если не отключены
отдельно/не заменены `HOME`. [S-20]

**Факт.** Документация описывает `OPENCODE_DISABLE_PROJECT_CONFIG=1` прежде
всего как отключение project `AGENTS.md`; код и локальная проверка 2.4.2
показывают более широкое действие (project `opencode.json`, `.opencode`,
project-агенты). [S-7, S-19, S-20, S-27]

**Факт.** В трекере OpenCode есть открытый umbrella-issue #36990 о
несовместимости V1→V2 переменных окружения; отдельные issue (#36837, #48853)
фиксировали, что в ранних v2 `OPENCODE_DISABLE_PROJECT_CONFIG` и
`OPENCODE_CONFIG` не работали как ожидалось. [S-23, S-24, S-25]

**Вывод.** Заявление A-5 («запуск из отдельного worktree/cwd с явным config
path; `.opencode`, глобальный конфиг и `AGENTS.md` проверяемого репозитория не
загружаются») **подтверждается условно**: только при `--standalone`, контроле
`HOME`/`OPENCODE_CONFIG_DIR` и `OPENCODE_DISABLE_PROJECT_CONFIG=1`, на
проверенной версии. Без `--standalone` переменные клиента не действуют на
общий сервер — это легко получить ложноположительный результат «изоляция
работает».

**Вывод.** Продуктовый агент можно держать в отдельном каталоге, не пересекаясь
с `.opencode`: если положить `opencode.jsonc` и `agents/review-orchestrator.md`
в `/opt/reviewer` и запустить с `OPENCODE_CONFIG_DIR=/opt/reviewer`, OpenCode
находит агента; `run --agent review-orchestrator` его принимает, а неизвестный
agent даёт `Agent not found`. [S-27]

**Предположение (не проверено).** Skill-файлы в отдельном
`OPENCODE_CONFIG_DIR` в локальном тесте не появились в `/api/skill`; возможно,
сказалась особенность вызова `api`/формата skill. Для skills нужна отдельная
проверка перед тем, как закладывать их в поставку.

#### 4.1.4. Primary agent, subagents и permissions

**Факт.** Режимы агентов: `primary`, `subagent`, `all`. Subagent запускается
только через инструмент `subagent`, всегда работает в фоне в отдельной дочерней
сессии; родитель получает отчёт, когда ребёнок уходит в idle, и после каждого
следующего раунда. [S-4, S-10]

**Факт.** Глубина вложенности по умолчанию — 1 (subagent не может запускать
своего subagent); параметр `experimental.subagent_depth` меняет это. [S-3]

**Факт.** Permissions родителя управляют тем, каких агентов он может запускать;
дочерний агент использует свои permissions, а не подмножество родительских.
Модель дочернего агента наследуется от родителя, если не задана явно. [S-4]

**Факт.** `permissions` — упорядоченные правила `allow`/`ask`/`deny` с
действиями `read`, `edit`, `shell`, `subagent`, `webfetch`, `websearch`,
`external_directory` и др. Последнее совпавшее правило выигрывает. [S-5]

**Факт.** `external_directory` в v2 по умолчанию разрешён; в v1 был prompt. Это
значит, что read/edit вне worktree по умолчанию не спрашивают подтверждения,
пока не добавлено явное правило. [S-5, S-15]

**Факт.** `shell` выполняется с правами пользователя хоста — файловая система,
процессы и сеть; это не sandbox. [S-5]

**Факт.** `--auto` не отменяет `deny`; он авто-одобряет только `ask`, которые
не запрещены. В non-interactive режиме без `--auto` `ask` и так отклоняется.
[S-2, S-17]

**Вывод.** Read-only сабагент технически выражается permissions (`edit:* deny`,
`shell:* deny`, `webfetch/websearch deny`, `external_directory:* deny`,
`subagent` allow только для нужных ролей). `hidden: true` — только видимость,
не security-граница. [S-4, S-5]

**Факт.** `execute` (Code Mode) позволяет агенту запускать JavaScript и
параллельные независимые вызовы инструментов; вложенные инструменты всё равно
проверяют свои permissions. Если запретить `execute`, tools становятся прямыми
инструментами, и их всё равно нужно запрещать по отдельности. [S-10]

**Вывод.** Для subagents «параллельно» означает несколько фоновых child-сессий;
это не изолированные процессы и не отдельные контейнеры. Изоляция D-041 должна
обеспечиваться снаружи (worktree/контейнер), а не только permissions.

#### 4.1.5. Skills, MCP, plugins, structured output

**Факт.** Skills ищутся в global/project каталогах, в `.claude/skills` и
`.agents/skills`; загружаются инструментом `skill`, permissions действуют по ID.
`opencode/autoinvoke: false` скрывает skill из списка, но не удаляет его. [S-8]

**Факт.** MCP-серверы бывают local/remote; по умолчанию их tools доступны через
Code Mode, `codemode: false` выставляет tools напрямую. MCP tools занимают
контекст; permissions/policies могут запретить сервер или отдельный tool;
таймауты настраиваются. [S-9]

**Факт.** Плагины v2 — новый API; V1-плагины не работают. Политика
`plugin.use` может не загружать плагин, но политики **не sandbox-ят код
плагина**. [S-6, S-15]

**Факт.** В v2 API `session.prompt` принимает `text`, `files`, `agents`,
`skills`, `metadata`, `delivery`, `resume`, но не содержит `format` или
`json_schema`. [S-22]

**Факт.** `opencode run --format json` управляет потоком событий, а не схемой
ответа модели; issue #9320 фиксирует отсутствие CLI-флага для JSON Schema. В
changelog v2.4.3 появились экспериментальные `agent()`/`llm()` с optional JSON
Schema в Code Mode за флагом `codemode_agents`; это не стабильный контракт
2.4.2. [S-16, S-26]

**Вывод.** D-038 (B возвращает JSON, C валидирует) **не получает готового
механизма structured output от OpenCode**. Нужен собственный контракт: либо
парсинг финального текста/JSON-блока, либо tool-call с собственной схемой, либо
экспериментальный Code Mode-путь с фиксацией версии. Это следствие для OQ-26 и
spec, а не выбор.

#### 4.1.6. Сессии, persistence и контейнер

**Факт.** Сессии хранятся в SQLite-базе (`opencode.db` в data-каталоге);
`OPENCODE_DB` переопределяет путь, включая `:memory:`. Есть `session export` /
`import`, `--archived` для scripted/CI-сессий. [S-2, S-14, S-21]

**Факт.** Официальный Docker-образ —
`ghcr.io/anomalyco/opencode:<version>`; entrypoint — `opencode`, для API нужно
передать `serve`. Пароль Basic auth задаётся `OPENCODE_PASSWORD`, username
всегда `opencode`. [S-13]

**Факт.** Dockerfile официального образа не задаёт `USER`; по умолчанию
контейнер работает root. [S-28]

**Факт.** `opencode run` обрабатывает SIGINT/SIGTERM: отменяет сессию и фоновые
задачи и завершается. [S-17]

**Факт.** У провайдера есть таймауты на заголовки/чанки (по умолчанию 5 минут,
10 для Gemini/DeepSeek, 15 минут между чанками) и до трёх retry на timeout; но
общего таймаута на весь `opencode run` нет. [S-12]

**Вывод.** Для продукта таймаут должен задаваться снаружи (supervisor/container
stop), а не ожидаться от OpenCode. Для каждого прогона нужен свой data-каталог
или `OPENCODE_DB=:memory:`/временная БД, иначе сессии и состояние будут
накапливаться и смешиваться между прогонами.

### 4.2. GitHub-интеграция

#### 4.2.1. Доставка событий

**Факт.** Вебхук подписывается HMAC SHA-256; заголовок
`X-Hub-Signature-256`; сравнение должно быть timing-safe; секрет хранится на
сервере. [S-29]

**Факт.** В delivery есть `X-GitHub-Event`, `X-GitHub-Delivery`,
`X-Hub-Signature-256`; payload ограничен 25 MB; при превышении GitHub не
доставляет payload. [S-30]

**Факт.** Сервер должен ответить 2xx за 10 секунд; рекомендация — сразу
поставить в очередь и обрабатывать асинхронно. [S-31]

**Факт.** GitHub **не** redeliver-ит неудачные доставки автоматически; ручной
redeliver доступен за 3 дня, `X-GitHub-Delivery` при redeliver тот же. [S-32]

**Факт.** Для repository webhook нужен admin репозитория; для organization
webhook — owner организации; на один тип события можно создать до 20 вебхуков.
[S-33]

**Факт.** Для PR доступны действия `pull_request`: `opened`, `synchronize`,
`reopened`, `ready_for_review`, `closed`, `converted_to_draft`, `edited` и др.
Для комментариев: `issue_comment` (timeline PR/issue), `pull_request_review_comment`
(diff), `pull_request_review` (`submitted`/`edited`/`dismissed`),
`pull_request_review_thread` (`resolved`/`unresolved`). [S-30]

**Факт.** Polling возможен через `GET /repos/{owner}/{repo}/pulls` с
`state=open`, `sort=updated`; conditional requests с ETag/Last-Modified дают 304
и не расходуют primary rate limit. GitHub рекомендует webhooks вместо polling;
для polling советует стабильный порядок и фильтры. [S-36, S-40]

**Факт.** GitHub Actions как альтернатива требует workflow в каждом
репозитории; работа с untrusted PR и `pull_request_target`/`workflow_run`
создаёт риск компрометации, а self-hosted runners не рекомендуются для
публичных репозиториев. [S-44]

**Вывод.** Для централизованного продукта webhook — единственный вариант,
который не требует ставить workflow в каждый allowlist-репозиторий. Но
отсутствие автоматического redeliver означает, что C нужен reconciliation
(периодический polling/повторная проверка), иначе события теряются при
недоступности сервиса. Это следствие для OQ-1, OQ-7, OQ-24.

**Вывод.** Права на создание webhook — отдельное организационное ограничение:
не любой PAT/пользователь сможет настроить repository webhook. Это надо
учитывать в инструкции по установке (OQ-13), но не путать с правами на review.

#### 4.2.2. PAT: типы, scopes, идентичность

**Факт.** Fine-grained PAT ограничен ресурсным владельцем и выбранными
репозиториями, но имеет ограничения: public repos без членства, outside
collaborators, несколько организаций, лимит 50 токенов, approval организации.
Classic PAT даёт доступ ко всем репозиториям, к которым имеет доступ владелец.
[S-37]

**Факт.** PAT действует от имени владельца: «token has the same capabilities …
that the owner of the token has» и предназначен для доступа «on behalf of
yourself». [S-37]

**Факт.** Для `POST /pulls/{n}/reviews`, комментариев и reply нужен
fine-grained permission `Pull requests: write`; issue comments также доступны
через `Issues: write` (в таблице отмечено дополнительное permission); для
чтения кода — `Contents`. [S-38]

**Факт.** Автор PR не может approve собственный PR. [S-42]

**Вывод (важный).** При PAT от имени Романа все review и комментарии
публикуются как Роман, а не как отдельный бот. Это значит:

- на своём PR агент не сможет сделать `APPROVE` (self-approval запрещён);
- на чужом PR `APPROVE` будет считаться approval-ом Романа, если у него есть
  write/admin;
- визуально и в audit trail это действия Романа, а не бота; для D-034
  («живое общение») это может быть плюсом, но для прозрачности автоматизации —
  риск.

Это не решение, а ограничение D-039, которое нужно явно учесть в `spec`
(OQ-6, OQ-27). Отдельный machine user с PAT — вариант, но он требует отдельного
аккаунта и отдельного решения.

**Факт.** Для `resolveReviewThread`/`unresolveReviewThread` REST-аналога нет,
только GraphQL. По сообщению community (август 2026), fine-grained PAT с
`Pull requests: write` недостаточно: mutation требует ещё `Contents: write`;
официальная документация permission не описывает. [S-45, S-58]

**Вывод.** Если в scope войдёт разрешение/закрытие тредов, PAT придётся
расширять до `Contents: write` (blast radius растёт) либо не делать этого
вовсе. Это отдельный пункт для OQ-3/OQ-6.

#### 4.2.3. Review API

**Факт.** `POST /repos/{owner}/{repo}/pulls/{pull_number}/reviews` принимает
`commit_id`, `body`, `event` (`APPROVE`, `REQUEST_CHANGES`, `COMMENT`) и
`comments[]` с `path`, `position` или `line`/`side`/`start_line`/`start_side`.
`body` обязателен для `REQUEST_CHANGES` и `COMMENT`; для `APPROVE` — нет.
`commit_id` по умолчанию — последний коммит PR. [S-34]

**Факт.** `position` считается от `@@`-хунка и объявлен «closing down»; для
новых интеграций рекомендуются `line`/`side`. Строка должна быть в diff; иначе
— 422. [S-34, S-35]

**Факт.** Один review может содержать несколько inline-комментариев; лимит
числа комментариев в документации не указан. `GET /pulls/{n}/files` отдаёт
максимум 3000 файлов, `GET /pulls/{n}/commits` — максимум 250 коммитов; diff
можно получить media type `application/vnd.github.v3.diff`. [S-34, S-36]

**Факт.** `REQUEST_CHANGES` на protected branch с required reviews блокирует
merge, пока review не будет dismissed/approved; branch protection может
dismiss-ить stale approvals при новых коммитах. [S-41]

**Факт.** Approvals учитываются от пользователей с write/admin; Copilot
approvals по умолчанию не считаются. [S-42, S-43]

**Факт.** Официального `Idempotency-Key` в REST API не описано; conditional
requests для `POST`/`PUT`/`PATCH`/`DELETE` не поддерживаются. [S-40]

**Вывод.** Идемпотентность публикации нужно строить самостоятельно:
check-then-create по `commit_id` + маркеру/типу события, хранить `review.id`,
не retry-ить слепо на 5xx, а сначала проверять, не создался ли review. Иначе
возможны дубли (особенно при 502/timeout). Это следствие для OQ-7/OQ-24.

**Вывод.** Позиции inline-комментариев надо валидировать по diff до публикации;
C не может «переписать» позицию, не нарушая D-038. Если позиция невалидна,
варианты — отбросить комментарий, опубликовать его в summary или пометить
review неполным; выбор — в spec (OQ-20/OQ-24).

**Факт.** Лимиты GitHub: 5000 запросов/час для authenticated; secondary limits:
100 concurrent, 900 points/min, 80 content-generating/min и 500/hour;
`retry-after`/`x-ratelimit-*` — источники истины. [S-39]

**Вывод.** Один review с пачкой inline-комментариев экономнее, чем отдельные
`POST` на каждый комментарий; при этом создание контента всё равно ограничено
80/min, поэтому очередь должна сериализовать публикации. [S-39]

#### 4.2.4. Ответы в треде

**Факт.** `issue_comment` покрывает комментарии в timeline PR; комментарии к
diff — `pull_request_review_comment`. [S-30]

**Факт.** Reply к review-комментарию:
`POST /pulls/{n}/comments/{comment_id}/replies`; `comment_id` должен быть
top-level комментарием, reply на reply не поддерживается. `in_reply_to`
используется при создании комментария, а не в reply-эндпоинте. [S-35]

**Факт.** Для issue comment ответ публикуется через
`POST /issues/{issue_number}/comments`. [S-59]

**Вывод.** Для S-3 нужно различать два типа тредов и хранить ID top-level
комментария. Reply на reply придётся либо адресовать в тот же top-level тред,
либо не поддерживать. Разрешение треда — только GraphQL и с отдельными
правами. Это следствие для OQ-3.

#### 4.2.5. Same-repo only

**Факт.** В PR payload есть `head.repo.full_name`, `head.sha`, `base.repo`;
для fork PR `head.repo` — другой репозиторий. [S-36]

**Вывод.** Фильтр same-repo можно сделать до постановки в очередь:
`head.repo.full_name == base.repo.full_name` (или сравнение `repo.id`). Это
снимает необходимость checkout-ить форк и снижает риск, но **не** делает код
same-repo PR доверенным: ветку может пушить любой collaborator с write. [S-36,
S-44]

### 4.3. Очередь, состояние и идемпотентность

**Факт.** PostgreSQL поддерживает `SELECT ... FOR UPDATE ... SKIP LOCKED` —
конкурентные воркеры могут выдавать разные строки без блокировки всей таблицы.
[S-49]

**Факт.** SQLite WAL даёт конкурентное чтение и одну запись; WAL не работает
на network FS. [S-51]

**Факт.** BullMQ (Redis) даёт `attempts`, fixed/exponential backoff, jitter и
failed set; это отдельный сервис. [S-50]

**Вывод.** Варианты для прототипа:

| Вариант | Плюсы | Минусы / ограничения |
|---|---|---|
| In-process очередь | Нет инфраструктуры, минимум кода | Нет durability, теряется при рестарте, нет multi-worker, сложно debounce/supersede |
| SQLite (WAL) | Один файл, простота, durability, `OPENCODE_DB` уже SQLite | Один writer, один хост; не для нескольких контейнеров на разных машинах |
| PostgreSQL | Durable, multi-worker, транзакции, `SKIP LOCKED`, удобное состояние прогонов | Ещё один сервис в compose; нужен schema/migrations |
| Redis/BullMQ | Готовые delayed jobs, retries/backoff, concurrency | Ещё один сервис; durable-настройки и потеря данных при неверной конфигурации; состояние прогонов всё равно нужно |

Это сравнение, а не выбор: для одного контейнера/одного хоста SQLite может
быть достаточным; для нескольких воркеров PostgreSQL выглядит менее
специализированным, чем Redis+BullMQ. Решение — `scope`/`spec` (OQ-7).

**Вывод.** Ключ дедупликации не может быть только `X-GitHub-Delivery`: при
redeliver он тот же, но `opened` и `synchronize` для одного PR имеют разные
delivery ID. Практичный состав ключа — `repo + PR + head SHA + purpose`
(`review`/`reply`) плюс `comment ID` для reply; delivery ID — для подавления
повторной доставки того же события. [S-30, S-32]

**Вывод.** Нужны:

- debounce `synchronize` (например, окно ожидания, чтобы не запускать ревью на
  каждый промежуточный коммит);
- per-PR lock/serialization;
- supersede: если появился новый head SHA, старый прогон помечается
  устаревшим; публикация проверяет актуальность head SHA и состояния PR;
- retry только для transient-ошибок, с backoff и DLQ;
- отдельная политика для 422 (невалидная позиция) — не retry, а деградация;
- таймауты на уровне контейнера/процесса, не только OpenCode;
- состояние: run id, repo, PR, head SHA, trigger, status, attempts, timestamps,
  error code, cost/tokens, `review.id`/`comment.id`; без пользовательского
  аудита (D-035).

Это следствия для OQ-7, OQ-8, OQ-10, OQ-24.

**Предположение.** Для прототипа объём состояния мал (сотни прогонов), поэтому
отдельная БД под аудит не нужна; достаточно таблицы прогонов и структурных
логов. Проверяется на реальных PR.

### 4.4. Модель, провайдер и стоимость

**Факт.** OpenCode конфигурирует провайдеров через `providers`:
`package`, `settings` (`baseURL`, `apiKey`), `models`, `limit.context`,
`limit.output`, `variants`. Поддерживаются OpenRouter, Anthropic, OpenAI,
Bedrock, Vertex, Azure, локальные Ollama/LM Studio/vLLM и любой
OpenAI-compatible endpoint. [S-11, S-12]

**Факт.** Если выбранная модель недоступна, OpenCode может fallback-нуться на
самую новую доступную модель; для продукта это означает риск незапланированной
модели/провайдера. [S-11]

**Факт.** Для модели можно задать `limit.context`/`limit.output`; при
отсутствии каталога OpenCode предполагает 200k/32k. Есть автоматическая
компакция контекста. [S-11]

**Факт.** Данные, отправляемые провайдеру, включают код, diff, комментарии и
прочие тексты, попавшие в промпт. Политики различаются:

- Anthropic API: inputs/outputs удаляются в течение 30 дней, кроме
  исключений/ZDR; [S-52]
- OpenAI: по умолчанию не обучает на данных, API Platform входит в
  обязательства; [S-53]
- OpenRouter: retention/training зависит от провайдера; у DeepSeek указано
  «may train», есть zero-retention провайдеры. [S-54]

**Вывод.** Для прототипа выбор провайдера — не только цена, но и:
retention/training, доступность из контейнера, стабильность модели, наличие
ZDR. Если код приватный, OpenRouter с провайдером «may train» — плохой default;
локальная модель снимает вопрос egress, но требует GPU/качества. Это OQ-23.

**Факт.** GitHub Copilot code review как рыночный ориентир: примерно $0.25 за
Lite, $1.50 за Balanced, $10 за Max за review; это оценка GitHub, не наша
стоимость. [S-43]

**Вывод.** Стоимость собственного прогона зависит от модели, размера diff,
числа subagents и повторов. Её нужно измерять по факту (токены/стоимость в
событиях/логах), а не оценивать заранее. Для прототипа разумно иметь лимит на
прогон и на PR, но конкретные значения — OQ-10/spec.

**Факт.** PR-Agent использует «PR Compression» для больших PR; это признанный
подход в prior art. [S-55]

**Вывод.** При diff больше контекста нужна стратегия: compression/chunking,
 incremental diff, отказ от полного ревью с пометкой «неполный review». Это
следствие для OQ-24/OQ-26; выбор — spec.

### 4.5. Безопасность и sandbox

**Факт.** OWASP LLM01:2025: indirect prompt injection — это когда модель
принимает внешний текст (файлы, веб-страницы) и исполняет содержащиеся в нём
инструкции; fool-proof prevention нет. Меры: constrain behavior, validate
output, least privilege, human approval, segregation of untrusted content.
[S-46]

**Факт.** GitHub Copilot code review читает custom instructions/agent skills из
head branch PR, то есть из недоверенной ветки. Это подтверждает, что
repo-controlled инструкции — реальная поверхность атаки, а не теоретическая.
[S-43]

**Вывод.** Поверхности для нашего продукта: код/diff, комментарии, описание PR,
commit messages, имена ветвей, issue, `AGENTS.md`/`CLAUDE.md`/README,
CI/linter output, документация зависимостей. Даже если мы не загружаем
`AGENTS.md` как инструкции, код и комментарии всё равно недоверенные. Это
следствие для OQ-21/R-4.

**Факт.** `shell` в OpenCode имеет права пользователя хоста; `external_directory`
в v2 разрешён по умолчанию. [S-5]

**Вывод.** Контейнер — обязательная граница, а не «дополнительная». Внутри
контейнера: non-root, read-only rootfs, только checkout, без docker socket,
`--network none` или egress allowlist, CPU/RAM/pids/time limits, `--cap-drop
ALL`, tmpfs для временных файлов. Docker это позволяет. [S-47, S-48]

**Факт.** Официальный образ OpenCode по умолчанию root; LSP в v2 не
запускается. [S-28, S-15]

**Вывод.** Если использовать официальный образ, нужен свой Dockerfile/derivative
с non-root пользователем; линтеры/тесты запускать отдельным контейнером без
секретов и без сети (или с минимальной сетью), а не в контейнере агента. Иначе
код PR и линтеры делят среду с агентом и, возможно, с токенами.

**Вывод.** Политика инструментов B: read-only (`read`, `grep`, `glob`), deny
`edit`, `shell`, `webfetch`, `websearch`, `external_directory`, `mcp.use`,
`skill.use` (кроме продуктового skill), `plugin.use`, `subagent` — только
разрешённые роли. `--auto` допустим только после того, как все опасные
действия явно `deny`; иначе auto-approve расширяет blast radius. [S-5, S-6,
S-10, S-17]

**Вывод.** Политика вывода C (OQ-20) и D-038 находятся в напряжении: D-038
запрещает C переписывать текст, но безопасность требует фильтрации
секретов/PII/URL/инструкций. Варианты: (а) B жёстко ограничен промптом и
схемой, C только валидирует/отклоняет; (б) C применяет allowlist/deny и
отклоняет review целиком, не переписывая; (в) пересмотреть D-038, если нужна
санитизация с переписыванием. Это не решение, а явный конфликт для spec.

**Вывод.** Секреты: GitHub PAT — только у C; B не должен иметь GitHub-токен.
Если B не имеет токена, он не может читать GitHub API, но C может передать ему
diff/комментарии/файлы. Это уменьшает blast radius, но не устраняет prompt
injection. Токен — в secret store/`.env`, не в образе, не в логах, с ротацией.
[S-37, S-46]

**Вывод.** Blast radius PAT: classic PAT видит все репозитории владельца;
allowlist — проверка в нашем коде, не граница прав. Fine-grained PAT с
allowlist-репозиториями и `Pull requests: write` + `Contents: read` — более
узкий вариант; если нужен thread resolve, возможно `Contents: write`. [S-37,
S-38, S-58]

### 4.6. Политика PR

**Факт.** Draft PR можно отличить по `draft: true`; `ready_for_review` —
отдельное действие. Closed/merged — отдельные действия/поля. [S-30, S-36]

**Факт.** `REQUEST_CHANGES` блокирует merge на protected branch; `APPROVE`
учитывается от write/admin; автор PR не может approve свой PR. [S-41, S-42]

**Факт.** Copilot code review по умолчанию оставляет `COMMENT`, approvals
выключены; при re-review может повторять те же комментарии. [S-43]

**Вывод.** Разумные кандидаты политики (не решения):

- draft — не ревьюить до `ready_for_review`;
- bot PR — пропускать, чтобы не зациклиться; как минимум игнорировать PR,
  созданные самим агентом/его PAT-пользователем;
- closed/merged — не публиковать, проверять состояние перед публикацией;
- human `REQUEST_CHANGES` — не approve, только `COMMENT` (кандидат);
- human review/approval — не шуметь повторным review без нового commit;
- `APPROVE`/`REQUEST_CHANGES` — только при явной политике и с учётом
  branch protection; иначе `COMMENT`-only.

Это следствия для OQ-4, OQ-27, R-3, R-18. Конкретный выбор — `spec`.

**Вывод.** При PAT от имени Романа «бот» не выглядит ботом; если это
неприемлемо, нужен отдельный machine user или GitHub App (последний исключён
D-039). Это политическое/продуктовое решение, не исследовательское.

### 4.7. Противоречия и пробелы в источниках

| Что | Расхождение | Как трактуем |
|---|---|---|
| `OPENCODE_DISABLE_PROJECT_CONFIG` | Документация [S-7] говорит прежде всего про `AGENTS.md`; код [S-19, S-20] и локальный тест [S-27] показывают отключение project config/agents | Для 2.4.2 доверяем коду и тесту; для контракта продукта фиксируем «поведение версии», а не обещание docs |
| `OPENCODE_CONFIG` | Issue #36990 [S-23] и #48853 [S-25] говорят, что в v2 переменная игнорируется; локальный тест 2.4.2 [S-27] показывает, что она работает как additive config | Считаем, что поведение изменилось между версиями; нужен pin и regression-тест |
| Structured output | Issue #9320 [S-26] упоминает `session.prompt` с `format: { type: "json_schema" }`; OpenAPI v2 [S-22] такого поля не содержит | Для 2.4.2 считаем, что стабильного API нет; экспериментальный Code Mode в 2.4.3 [S-16] — отдельный путь |
| Лимит inline-комментариев | Официальная документация Review API не называет лимит [S-34] | Считаем неизвестным; нужен тест, не выдумываем число |
| `resolveReviewThread` permissions | Официальная документация GraphQL не описывает required permission [S-45]; community-отчёт [S-58] говорит о `Contents: write` | Считаем вторичным свидетельством; перед использованием нужен тест с PAT |
| Webhook retries | GitHub не redeliver-ит автоматически [S-32], но не гарантирует и порядок доставки | Считаем, что нужна собственная reconciliation/идемпотентность; порядок не предполагаем |

### 4.8. Prior art (кратко)

**PR-Agent.** Open-source AI PR reviewer (MIT), команды `/describe`, `/review`,
`/ask`; запуск из PR-комментария, webhook, CI, terminal; GitHub/GitLab/
Bitbucket/Azure DevOps/Gitea; PR compression для больших PR; LiteLLM для
провайдеров; self-hosted. [S-55, S-56]

**GitHub Copilot code review.** Нативный GitHub-продукт: summary + inline,
severity High/Medium/Low, suggested changes; по умолчанию `COMMENT`, approvals
выключены; стоимость-ориентир; читает инструкции из head branch; не отвечает на
комментарии; использует Actions и эфемерное окружение. [S-43]

**CodeRabbit.** Коммерческий продукт: автоматические review, inline, chat,
профили, agent loops, codegraph, security/verify; заявления вендора не
проверялись независимо. [S-57]

**Вывод.** Общие паттерны: summary + inline, severity, comment-only default,
re-review по новым коммитам, конфигурация инструкций, ограничение шума. Наше
отличие по концепции — OpenCode с несколькими read-only subagents и собственным
JSON-контрактом B→C; это не копия готового продукта, но и не гарантия качества
без проверки на реальных PR.

## 5. Следствия для концепции, скоупа и spec

### 5.1. Проверка допущений

| Допущение | Статус | Следствие |
|---|---|---|
| A-2: OpenCode можно запускать неинтерактивно и конфигурировать отдельным каталогом агента | Подтверждено условно | `opencode run` есть; отдельный каталог агента работает через `OPENCODE_CONFIG_DIR`; нужен `--standalone` и pinned-версия. [S-1, S-2, S-27] |
| A-3: GitHub API позволяет review, inline, approve/request changes, ответы | Подтверждено | Review API и reply есть; approve/request changes — тот же API; есть ограничения self-approval, прав и branch protection. [S-34, S-35, S-42] |
| A-5: Изоляция от `.opencode`, глобального конфига и `AGENTS.md` | Подтверждено условно | Только при `--standalone`, `OPENCODE_DISABLE_PROJECT_CONFIG=1`, контроле `HOME`/`OPENCODE_CONFIG_DIR`; иначе общий сервер игнорирует env клиента. [S-19, S-20, S-27] |
| A-8: PAT достаточно; allowlist — фильтр | Подтверждено с оговорками | Функционально достаточно; идентичность и blast radius — риски; fine-grained ограничения; thread resolve может требовать `Contents: write`. [S-37, S-38, S-58] |
| A-9: Runtime можно упаковать в контейнеры | Подтверждено | Официальный образ есть; но root по умолчанию и нет sandbox внутри; нужен свой hardening. [S-13, S-28] |
| A-10: OpenCode подходит как движок | Частично | Headless/агенты/skills/MCP есть; нет стабильного structured output; версия/конфиг чувствительны; качество ревью не проверялось. [S-16, S-22, S-26] |

### 5.2. Что это меняет для OQ

- **OQ-1 (доставка):** webhook — централизованный вариант, но требует admin
  репозитория/owner организации и собственного reconciliation; polling —
  резерв, conditional requests экономят лимит; Actions — не централизован и
  несёт риски untrusted code. [S-29…S-33, S-40, S-44]
- **OQ-6 (PAT):** минимально `Pull requests: write` + `Contents: read`;
  identity = владелец PAT; self-approval невозможен; thread resolve может
  требовать `Contents: write`; classic PAT — широкий blast radius. [S-37,
  S-38, S-42, S-58]
- **OQ-7 (очередь):** кандидаты — SQLite/Postgres/Redis; ключ дедупликации —
  repo+PR+head SHA+purpose; supersede, per-PR lock, retries; idempotency key
  от GitHub нет. [S-49…S-51, S-40]
- **OQ-9 (изоляция):** рецепт проверки — `--standalone`, fake/controlled
  `HOME`, пустой `OPENCODE_CONFIG_DIR`, `OPENCODE_DISABLE_PROJECT_CONFIG=1`,
  `OPENCODE_DISABLE_CLAUDE_CODE=1`, `OPENCODE_DB=:memory:`/temp, cwd=checkout;
  пиновать версию и проверять `debug config`/`debug agents` на каждом релизе.
  [S-19…S-21, S-27]
- **OQ-16 (subagents):** read-only через permissions; subagents всегда в фоне,
  глубина 1; параллельность — это child-сессии, не процессы; состав/число —
  решение spec. [S-4, S-10]
- **OQ-18 (launch contract):** CLI `run --standalone` проще, чем `serve`;
  JSONL-парсинг, exit code 0/1, нет prompt-file, нет общего таймаута; `serve`
  даёт HTTP API и Basic auth, но сложнее. [S-1, S-2, S-13, S-17]
- **OQ-20 (публикация):** один review с пачкой inline экономнее; позиции
  валидировать по diff; при невалидной позиции — деградация; фильтрация
  вывода конфликтует с D-038. [S-34, S-35, S-39]
- **OQ-21 (prompt injection):** OWASP-меры; B без GitHub write-токена;
  read-only tools; C валидирует/отклоняет; контейнер; не загружать
  repo-инструкции; но код/комментарии всё равно недоверенные. [S-46, S-43]
- **OQ-23 (модель):** выбрать провайдера с приемлемыми retention/training;
  pin-модель, отключить fallback; локальная модель — вариант без egress, но с
  требованиями к GPU/качеству. [S-11, S-52…S-54]
- **OQ-26 (JSON contract):** своего механизма schema output в v2 нет;
  контракт — наша ответственность; экспериментальный Code Mode JSON Schema
  в 2.4.3 — не стабильная база. [S-16, S-22, S-26]
- **OQ-27 (PR policy):** draft/bot/closed/human review; comment-only default —
  кандидат; approve/request changes — только по политике; branch protection
  учитывать. [S-41…S-43]

### 5.3. Риски, которые нужно обновить

- **R-4 (prompt injection):** подтверждён; добавить, что repo-instructions
  читаются из head branch даже у Copilot, а shell/external_directory в OpenCode
  не sandbox. [S-43, S-5]
- **R-5 (секреты/PII):** подтверждён; данные уходят провайдеру; retention
  зависит от провайдера. [S-52…S-54]
- **R-7 (дубли review):** подтверждён; официального idempotency key нет, 5xx может создать
  дубль. [S-40]
- **R-8 (зависшие прогоны):** подтверждён; общего таймаута OpenCode нет;
  нужен внешний supervisor. [S-12, S-17]
- **R-12 (лимиты GitHub):** подтверждён; 5000/час, secondary limits, 3000
  files, 250 commits, 25 MB payload. [S-30, S-36, S-39]
- **R-17 (широкий PAT):** подтверждён; classic PAT видит все репозитории;
  fine-grained ограничения. [S-37]
- **Новый риск R-19:** версионная хрупкость OpenCode v2 (env/config/plugin
  compatibility, отсутствие structured output); нужен pin и smoke-проверка
  конфигурации. [S-15, S-23, S-26]
- **Новый риск R-20:** PAT-идентичность: review выглядит как действие владельца
  PAT; self-approval невозможен; approval может считаться approval-ом Романа.
  [S-37, S-42]
- **Новый риск R-21:** потеря webhook-событий без автоматического redeliver;
  нужен reconciliation. [S-32]
- **Новый риск R-22:** inline-позиции и лимиты Review API (422, 3000 files,
  250 commits) могут сделать review неполным. [S-34, S-36]
- **Новый риск R-23:** fallback OpenCode на другую модель/провайдера может
  нарушить ожидания по стоимости/данным. [S-11]
- **Новый риск R-24:** thread resolve требует GraphQL и, возможно,
  `Contents: write`; это расширяет PAT. [S-45, S-58]

### 5.4. Возврат фазы?

Исследование **не опровергает** концепцию v2 и не требует возврата в
`concept`: headless-запуск, subagents, review API и PAT-интеграция существуют.
Но два пункта нужно явно перепроверить в `scope`/`spec`:

1. D-038 и политика вывода C: если безопасность потребует переписывать текст,
   D-038 придётся пересмотреть.
2. D-039 и идентичность: PAT от имени Романа означает, что «бот» не является
   отдельным актором; это влияет на approve/request changes и на восприятие
   ревью.

Это не решения; это вопросы к пользователю на фазе `scope`/`spec`.

## 6. Открытые вопросы и непроверенное

1. **Лимит inline-комментариев в одном review** официально не описан; 422 при
   превышении не проверялся. Нужен тест на стенде.
2. **Точное поведение `OPENCODE_DISABLE_PROJECT_CONFIG`** зависит от версии;
   в 2.4.2 локально работает шире, чем описано, но #36990 открыт. Нужен
   regression-тест при каждом обновлении.
3. **Skills/plugins из отдельного `OPENCODE_CONFIG_DIR`**: агент загрузился, но
   skill в `/api/skill` не появился; причина не установлена.
4. **Stdin/prompt-file**: документированного способа нет; поведение stdin не
   подтверждено. Нужен контракт запуска (argv/файл/SDK).
5. **Стабильность JSONL-событий `opencode run`**: формат не выглядит
   версионированным контрактом; нужна проверка на 2.4.x и при обновлениях.
6. **Стоимость и latency на реальном PR**: модельные вызовы не выполнялись;
   оценки только по формуле и рыночному ориентиру Copilot.
7. **Идемпотентность публикации**: нет официального idempotency key; нужен
   check-then-create и тест на 502/timeout.
8. **Права на thread resolve**: официальная документация не описывает
   permission; community-отчёт требует `Contents: write`. Нужен тест с
   fine-grained PAT.
9. **Поведение branch protection/ rulesets** для бота: зависит от настроек
   репозитория; нужен тестовый репозиторий с required reviews.
10. **Идентичность**: отдельный machine user vs PAT Романа — продуктовое
    решение; исследование не выбирает.
11. **Same-repo PR от collaborator**: код всё ещё недоверенный; нужен
    отдельный тест prompt injection через код/комментарии/README.
12. **Размер/ресурсы контейнера OpenCode**: не измерялись; влияет на лимиты и
    стоимость хостинга.
13. **Совместимость с self-hosted/приватным GitHub**: не проверялась; если
   целевой GitHub Enterprise, часть API/лимитов может отличаться.

## 7. Итог

- Главный технический вывод: OpenCode 2.4.2 **можно** использовать как
  headless-движок, но только с явным контролем версии, конфигурации и
  контейнера; «просто `opencode run`» не обеспечивает изоляцию.
- Главный продуктовый вывод: GitHub-интеграция через PAT и Review API
  реализуема, но PAT-идентичность, self-approval, branch protection и
  отсутствие idempotency key — не детали, а ограничения, которые нужно
  зафиксировать в spec.
- Главный риск: prompt injection и отсутствие стабильного structured output;
  оба требуют собственного контракта и проверки, а не доверия к движку.

Готовность: `RESEARCH_COMPLETE` — факты и ограничения собраны; непроверенные
пункты перечислены выше и не блокируют переход к `scope`, но должны быть
закрыты тестами до `spec`/`implement`.

## 8. Приложение. Локальные проверки (evidence)

Все проверки выполнялись во временном каталоге вне репозитория; реальные
токены/ключи не использовались. Версия: `opencode 2.4.2` (macOS).

```text
$ opencode --version
2.4.2

$ opencode run --standalone --model nonexistent/model "hi"
Error: Model unavailable: nonexistent/model
$ echo $?
1

$ opencode run --standalone --format json --model nonexistent/model "hi"
{"type":"error","timestamp":...,"sessionID":"ses_...","error":{"type":"provider.no-route","message":"Model unavailable: nonexistent/model"}}
$ echo $?
1
```

Проверка конфигурации (в каталоге `proj` с `.opencode/opencode.jsonc` и
project-агентом; `debug config`/`debug agents`):

| Условия | Наблюдение |
|---|---|
| без `--standalone`, env не задан | загружены global config и project `.opencode`; project-агент виден |
| без `--standalone` (shared service уже запущен), `OPENCODE_CONFIG`/`OPENCODE_DISABLE_PROJECT_CONFIG` | выдача не изменилась: общий сервер не получил env клиента |
| `--standalone`, `OPENCODE_DISABLE_PROJECT_CONFIG=1` | project config и project-агент исчезли; global config остался |
| `--standalone`, `OPENCODE_CONFIG_DIR=<пустой>` | global config исчез, project `.opencode` остался |
| `--standalone`, `OPENCODE_CONFIG=<файл>` | явный config добавлен; project config также загружен |
| `--standalone`, `OPENCODE_CONFIG=<файл>` + `OPENCODE_DISABLE_PROJECT_CONFIG=1` + пустой `OPENCODE_CONFIG_DIR` | остался только явный config |
| `HOME=<пустой каталог>` | global config исчез |

Проверка отдельного каталога продукта:

```text
$ HOME=<temp>/fakehome \
  OPENCODE_CONFIG_DIR=<temp>/product \
  OPENCODE_DISABLE_PROJECT_CONFIG=1 \
  opencode --standalone debug agents
# в списке есть build и review-orchestrator

$ ... opencode run --standalone --agent review-orchestrator --model nonexistent/model "hi"
Error: Model unavailable: nonexistent/model   # агент найден

$ ... opencode run --standalone --agent does-not-exist --model nonexistent/model "hi"
Error: Agent not found: "does-not-exist"
```

Эти наблюдения верны для 2.4.2 и не гарантируют такое же поведение в 2.4.3+
без повторного прогона.
