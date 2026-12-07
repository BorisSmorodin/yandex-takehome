# reviewer/agent — продуктовый OpenCode config dir

Каталог продуктовой конфигурации OpenCode, которую видит B-контейнер
(spec §7.1–§7.3, §11, §14.1). Монтируется read-only в
`/opt/reviewer/config`; в образ не копируется.

## Состав

| Путь | Назначение |
|---|---|
| `opencode.jsonc` | generic OpenAI-compatible провайдер из env (`PROVIDER_NAME`/`PROVIDER_MODEL`/`PROVIDER_BASE_URL`/`PROVIDER_API_KEY`), permissions, политики запрета fallback/MCP/plugins |
| `agents/review-orchestrator.md` | primary: читает input, запускает сабагентов, собирает единственный review JSON |
| `agents/review-context.md` | subagent: контекст изменения, call sites, конвенции, тесты |
| `agents/review-security.md` | subagent: security/data-safety/prompt-injection |
| `agents/review-style.md` | subagent: читаемость, структура, дублирование, maintainability |
| `skills/review-output/SKILL.md` | контракт `BEGIN_REVIEW_JSON`/`END_REVIEW_JSON`, поля, severity, caps, язык, tone |

`review-performance` в MVP не создаётся: spec §7.3 оставляет его опциональным
и вне MVP. Если он появится позже, его нужно добавить в `permissions`
(`subagent`) и в `policies` только после отдельного решения.

## Permissions

Конфиг задаёт «deny all, затем разрешить безопасное»:

- разрешены только `read`, `grep`, `glob`, `subagent`, `skill`;
- `read` ограничен `repo/**` и `input/**` (и абсолютными
  `/workspace/repo/**`, `/workspace/input/**`);
- `subagent` — только `review-context`, `review-security`, `review-style`;
- `skill` — только `review-output`;
- `shell`, `edit`, `webfetch`, `websearch`, `external_directory`, `question`,
  `execute` и все прочие действия запрещены;
- сабагенты дополнительно запрещают `subagent` и `skill`, поэтому не могут
  создавать вложенные сессии и не пишут JSON;
- `plugins` пуст, MCP-серверов нет; политики `provider.use`/`mcp.use`/
  `plugin.use`/`websearch.use`/`skill.use` закрывают fallback и сторонние
  расширения.

Провайдер (D-163, generic OpenAI-compatible):

- `PROVIDER_NAME`/`PROVIDER_MODEL` подставляются в `model`
  (`{env:PROVIDER_NAME}/{env:PROVIDER_MODEL}`), в ключ `providers` и в ключ
  `models`; `PROVIDER_BASE_URL` — в `settings.baseURL`;
- `PROVIDER_API_KEY` OpenCode берёт из env через `env`;
- OpenCode 2.4.2 подтверждённо подставляет `{env:...}` во всех этих местах,
  поэтому смена провайдера = изменение env, без правки файла и без генерации
  конфига;
- реальный URL, PAT, ключи и иные секреты в репозитории не хранятся. В
  примерах используется только placeholder.

## Проверка на хосте

Из корня репозитория, с пустым `HOME` и выключенным project config:

```sh
HOME=$(mktemp -d) \
OPENCODE_CONFIG_DIR="$PWD/reviewer/agent" \
OPENCODE_DISABLE_PROJECT_CONFIG=1 \
OPENCODE_DISABLE_CLAUDE_CODE=1 \
PROVIDER_NAME="alfagen" \
PROVIDER_MODEL="VIP-EVC-DeepSeek-V4.1-Flash" \
PROVIDER_BASE_URL="https://alfagen.example.invalid/v1" \
PROVIDER_API_KEY="test-only" \
opencode --standalone debug config

HOME=$(mktemp -d) \
OPENCODE_CONFIG_DIR="$PWD/reviewer/agent" \
OPENCODE_DISABLE_PROJECT_CONFIG=1 \
OPENCODE_DISABLE_CLAUDE_CODE=1 \
PROVIDER_NAME="alfagen" \
PROVIDER_MODEL="VIP-EVC-DeepSeek-V4.1-Flash" \
PROVIDER_BASE_URL="https://alfagen.example.invalid/v1" \
PROVIDER_API_KEY="test-only" \
opencode --standalone debug agents
```

Ожидается: в `debug config` только `reviewer/agent`; в `debug agents` есть
`review-orchestrator` (primary) и три read-only сабагента; project `.opencode`,
`AGENTS.md`, global config и `.claude` проверяемого репозитория не
подхватываются. Полный прогон с моделью и isolation checks выполняет T-6.

## Границы

- Это не dev harness `.opencode/`; каталоги не пересекаются.
- Skill — контракт и подсказка, а не security boundary: C/T-7 всё равно
  валидирует JSON, позиции и output policy.
- Конфиг не содержит секретов и не задаёт `OPENCODE_CONFIG`/inline config;
  entrypoint B отвергает такие переменные.
