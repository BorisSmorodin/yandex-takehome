# Архитектура и потоки

Диаграммы для быстрого входа в проект. Все схемы соответствуют коду на момент
приёмки W3 (`1344` теста). Если код меняется — диаграммы правятся в той же
задаче.

Mermaid-блок — источник истины: GitHub рендерит его сам. Рядом с каждым блоком
лежит PNG из `diagrams/` — та же схема для просмотра вне GitHub (PDF, IDE,
слайды). PNG собраны из этих же блоков через `@mermaid-js/mermaid-cli` 12.2.0
(`-b white --scale 2`); при правке схемы PNG пересобирается.

## Содержание

1. [Компоненты](#1-компоненты)
2. [Сквозной поток: от PR до review](#2-сквозной-поток-от-pr-до-review)
3. [Жизненный цикл job и run](#3-жизненный-цикл-job-и-run)
4. [Что B видит и чего не видит](#4-что-b-видит-и-чего-не-видит)
5. [Публикация: почему не бывает дублей](#5-публикация-почему-не-бывает-дублей)
6. [Отказы и что происходит](#6-отказы-и-что-происходит)
7. [Наблюдаемость](#7-наблюдаемость)
8. [Retention](#8-retention)

## 1. Компоненты

Три роли: **C** (control plane), **B** (reviewer, эфемерный контейнер) и
**D** (state). B не имеет GitHub-токена и не видит control network.

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 50, "rankSpacing": 90}}}%%
flowchart LR
    GH["GitHub<br/>PR, diff, reviews"]
    Dev["Ревьюер<br/>Roman"]

    subgraph compose["Compose project (control plane)"]
        direction TB
        API["app<br/>FastAPI<br/>webhook + /healthz /readyz /metrics"]
        Poller["poller<br/>polling reconciliation"]
        Worker["worker<br/>claim → checkout → run → publish"]
        Sweeper["sweeper<br/>lease recovery, GC, purge"]
        PG[("PostgreSQL 16<br/>jobs, runs, deliveries,<br/>poll_cursors, pr_locks")]
    end

    subgraph provider["reviewer-provider network"]
        B["B container<br/>OpenCode 2.4.2<br/>read-only rootfs<br/>uid 10002"]
    end

    LLM["OpenAI-compatible<br/>provider"]

    Dev -->|"review request"| GH
    GH -->|"webhook (HMAC)"| API
    Poller -->|"GET /pulls"| GH
    API --> PG
    Poller --> PG
    Worker --> PG
    Sweeper --> PG
    Worker -->|"docker run<br/>ephemeral"| B
    B -->|"POST /chat/completions"| LLM
    Worker -->|"POST /reviews<br/>event=COMMENT"| GH
```

![Компоненты и границы доверия](diagrams/components.png)

**Границы доверия**

| Компонент | GitHub PAT | Docker socket | DB | Provider key |
|---|---|---|---|---|
| `app` | да | нет | да | нет |
| `poller` | да (read) | нет | да | нет |
| `worker` | да | да (D-079) | да | да |
| `sweeper` | нет | да | да | нет |
| B | **нет** | нет | нет | да |

## 2. Сквозной поток: от PR до review

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub
    participant P as poller
    participant Q as PostgreSQL
    participant W as worker
    participant B as B container
    participant L as Provider

    GH->>P: GET /pulls?state=open&sort=updated (ETag)
    P->>Q: enqueue(trigger=polling, head_sha)
    Note over P,Q: dedup by (repo, pr, head_sha, purpose)<br/>daily cap checked here

    W->>Q: claim job, lease 900s
    W->>GH: GET PR + diff + comments
    alt diff > 20 MB
        Note over W: B не запускается:<br/>partial review пишет C
    else diff в пределах cap
        W->>W: git checkout head_sha, lock_down
        W->>B: docker run, read-only mounts, PROVIDER_*
        B->>L: POST /chat/completions
        L-->>B: JSON review
        B-->>W: JSONL stream
    end
    W->>W: extract last BEGIN_REVIEW_JSON block, validate
    opt invalid JSON / schema
        W->>B: один repair-прогон
    end
    W->>GH: POST /reviews (check-then-create)
    GH-->>Dev: COMMENT review + inline
    W->>Q: runs.status=published, review_id, timings, tokens
    W->>W: cleanup checkout + container
```

![Сквозной поток: от PR до review](diagrams/review-flow.png)

## 3. Жизненный цикл job и run

Job — единица очереди. Run — попытка исполнения job.

```mermaid
stateDiagram-v2
    direction LR
    state "Job" as J {
        [*] --> queued
        queued --> claimed: worker claim
        claimed --> done: published
        claimed --> failed: терминальная ошибка
        claimed --> skipped: фильтры, daily cap
        claimed --> superseded: новый head SHA
        claimed --> queued: transient retry (≤2)
    }
```

![Состояния job](diagrams/job-states.png)

Run проходит больше стадий — они видны в логах и в `runs.status`:

```mermaid
stateDiagram-v2
    direction TB
    [*] --> preparing: claim, checkout, inputs
    preparing --> running: B стартует
    preparing --> publishing: pre-B cap (diff > 20 MB)
    running --> validating: B вернул JSON
    running --> failed: timeout, crash, auth
    validating --> repairing: repair разрешён
    validating --> publishing: валиден
    repairing --> running: повторный B
    publishing --> published: review опубликован
    publishing --> failed: 4xx/5xx после retries
    publishing --> superseded: head SHA изменился
    published --> [*]
    failed --> [*]
    superseded --> [*]
```

![Состояния run](diagrams/run-states.png)

## 4. Что B видит и чего не видит

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 50, "rankSpacing": 90}}}%%
flowchart LR
    R["mount<br/>/workspace/repo<br/>checkout head SHA"]
    I["mount<br/>/workspace/input<br/>task, pr, diff, comments"]
    Cf["mount<br/>/opt/reviewer/config<br/>agent config, permissions"]
    CA["mount<br/>/opt/reviewer/ca/ca.pem<br/>optional internal CA"]
    E["env<br/>PROVIDER_NAME · PROVIDER_MODEL<br/>PROVIDER_BASE_URL · PROVIDER_API_KEY<br/>NODE_EXTRA_CA_CERTS / SSL_CERT_FILE"]

    B(["B runtime<br/>read-only rootfs<br/>non-root"])

    T["разрешено вызывать<br/>read · grep · glob<br/>subagent: context/security/style<br/>skill: review-output"]

    F["запрещено (fail closed)<br/>GITHUB_PAT · DATABASE_URL<br/>GITHUB_WEBHOOK_SECRET<br/>ALFAGEN_* · OPENCODE_CONFIG"]

    R --> B
    I --> B
    Cf --> B
    CA --> B
    E --> B
    B --> T
    B -. "не получает" .-> F
```

![Что B получает и чего не получает](diagrams/b-boundaries.png)

## 5. Публикация: почему не бывает дублей

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 50, "rankSpacing": 90}}}%%
flowchart LR
    Start(["publish request"]) --> List["GET /reviews<br/>check-then-create"]
    List --> Found{"review для<br/>head SHA есть?"}
    Found -->|да| Done(["published<br/>existing=true"])
    Found -->|нет| Post["POST /reviews<br/>event=COMMENT"]
    Post --> Ok{"201?"}
    Ok -->|да| Done2(["published"])
    Ok -->|"422 позиции"| Drop["drop inline,<br/>retry summary-only 1 раз"]
    Ok -->|"5xx / timeout"| Retry["retry ≤2<br/>B не перезапускается"]
    Ok -->|"ambiguity"| Fail["failed,<br/>review не создаётся"]
    Drop --> Done2
    Retry --> List
```

![Публикация review без дублей](diagrams/publication.png)

## 6. Отказы и что происходит

| Отказ | Поведение | Review |
|---|---|---|
| Проверка размера diff (>20 MB) | B не запускается | partial review, `diff_too_large` |
| B timeout (3300 с) | kill, remove | нет, `failed` |
| Malformed JSON | repair 1 раз | по результату repair |
| Невалидная позиция inline | drop finding | да, `review_complete=false` |
| 422 на позиции | drop inline, retry summary-only | да |
| 5xx / timeout GitHub | retry ≤2, check-then-create | да, без дубля |
| PR закрыт / draft / merged | skip перед публикацией | нет |
| Head SHA изменился | superseded | нет, старый не публикуется |
| Allowlist убран | skip | нет |
| PAT 401 | failed, без retry | нет |
| Daily cap | skip | нет |
| Lease истёк | requeue (preparing) или failed (started) | по состоянию |

## 7. Наблюдаемость

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 50, "rankSpacing": 90}}}%%
flowchart LR
    W["worker / poller / app"] -->|"JSON в stdout<br/>ts level service event message"| Logs["docker logs<br/>grep по run_id, event"]
    W -->|"in-process registry"| M["GET /metrics<br/>Prometheus text"]
    PG[("runs / jobs")] --> Recon["восстановление прогона<br/>по run_id"]
    M --> Prom["scrape"]
    Logs --> Op["оператор"]
    Recon --> Op
```

![Наблюдаемость](diagrams/observability.png)

## 8. Retention

```mermaid
%%{init: {"flowchart": {"nodeSpacing": 50, "rankSpacing": 110}}}%%
flowchart LR
    Sweep(["sweeper cycle<br/>каждые 300 с"])

    Sweep --> L["lease · expired lease<br/>preparing → queued<br/>started → failed"]
    Sweep --> C["lease · terminal run<br/>в активных статусах → закрыть"]
    Sweep --> Lk["lock · pr_locks<br/>expired"]
    Sweep --> Dj["db · jobs / runs<br/>старше DB_RETENTION_DAYS"]
    Sweep --> Dd["db · webhook_deliveries<br/>старше DELIVERY_RETENTION_DAYS"]
    Sweep --> Da["fs · artifacts<br/>старше DEBUG_ARTIFACT_<br/>RETENTION_HOURS"]
    Sweep --> Dc["docker · B-контейнеры<br/>label reviewer-run,<br/>не активны, > 24 ч"]
    Sweep --> Dr["fs · run-каталоги<br/>> 24 ч"]
```

![Retention и sweeper](diagrams/retention.png)

Каждый purge-этап изолирован: падение одного не останавливает остальные.
