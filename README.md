# AI Novel Studio

## Local setup

AI Novel Studio stores projects, outlines, prompt snapshots, workflow state, and
candidate batches locally. By default, its SQLite data is stored in
`./ainovel.db` in the directory where the server is started. The built-in Fake
Provider is the default deterministic workflow demonstration and makes no model
or network request.

Create the environment, install dependencies, apply the required Alembic migration, and start the server:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[test]"
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\uvicorn ainovel.app:app --host 127.0.0.1 --reload
```

Alembic upgrade is required before starting the application. Open [http://127.0.0.1:8000](http://127.0.0.1:8000).

The server accepts only `127.0.0.1`, `localhost`, and the test host. Always bind
Uvicorn to `127.0.0.1`; do not expose it on a LAN or the public internet because
the local workbench does not provide network-user authentication. Browser
mutations use signed, session-backed CSRF tokens. By default, a cryptographically
random session secret is generated for each server process; set
`AINOVEL_SESSION_SECRET` when sessions must survive a local restart.

## Architecture and maintenance

See [the refactor documentation](docs/refactor/refactor-plan.md) and
[the cleanup report](docs/refactor/code-cleanup-report.md) for verified changes,
compatibility constraints, and staged cleanup work.

## Migrations

For an existing local database, apply all available migrations before running the application:

```powershell
.\.venv\Scripts\alembic upgrade head
```

Pytest is configured to keep temporary test artifacts in the worktree-local `.pytest-tmp` directory, which Git ignores.

## Health checks

- `GET /health` is a process liveness check and always preserves the response `{"status":"ready"}` while the application can serve requests.
- `GET /ready` is a readiness check. It verifies database connectivity and that the database revision is at Alembic head, returning HTTP 503 with a diagnostic when the schema is absent or outdated.

## Tests

The default suite is offline and requires neither Ollama nor an OpenAI API key:

```powershell
Remove-Item Env:AINOVEL_RUN_OLLAMA_TESTS -ErrorAction SilentlyContinue
Remove-Item Env:AINOVEL_OLLAMA_MODEL -ErrorAction SilentlyContinue
Remove-Item Env:AINOVEL_ALLOW_REAL_OPENAI -ErrorAction SilentlyContinue
Remove-Item Env:AINOVEL_OPENAI_API_KEY -ErrorAction SilentlyContinue
Remove-Item Env:AINOVEL_DATABASE_URL -ErrorAction SilentlyContinue
.\.venv\Scripts\python -m pytest -q
```

## Fake workflow demo

Apply migrations and start the loopback-only workbench:

```powershell
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\uvicorn ainovel.app:app --host 127.0.0.1 --port 8000
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000), create or open a project,
approve its creation constitution and official outline, then choose Provider
`fake`, model `demo`, and 1–5 chapters. Run to the plan gate, approve the plan,
run to the candidate-content gate, and use the existing candidate-batch approval
before synchronizing the workflow decision.

Fake output verifies orchestration, persistence, crash-safe gates, and approval
boundaries. It does **not** evaluate or demonstrate literary quality.

## 剧情阶段路线图与滚动批次

项目已经有作者确认的创作宪法和官方大纲后，可在项目页填写“剧情阶段总体架构”。
保存架构、创建路线图提案、批准路线图和建立批次都不会调用模型。路线图生成按钮会
明确标注可能收费；它只生成一个待作者审阅的紧凑路线图版本，不会自动批准。

批准路线图后，每次只能建立 1–5 章的下一批任务。工作流先生成包含场景目标和可见
字符预算的批次计划，作者批准计划后才可生成正文；候选正文还须在批次页由作者批准，
阶段确认进度才会推进，之后才能建立下一批。页面同时显示批内序号、阶段序号和全书
序号。刷新任何 GET 页面都不会生成、重试、批准或推进状态。若路线图尝试停在
`RUNNING`，页面不会自动恢复、重置预算或另建提案，需先人工核查持久状态。

v2 正文仍须达到 4,500–6,000 个可见字符，目标约 5,200。首次生成过短时，每章最多
增加两轮有界修补调用；协议重试、工作流总调用数和 Token 预算仍分别受限，重启不会
重置计数。工作稿与正式候选正文分开展示，覆盖检查和批次批准也仍是独立作者门槛。
短稿修补只提供受限的补救机会，会增加模型调用和费用，并不保证文学质量。

See [Phase 2 operational boundaries](docs/phase-two-operational-boundaries.md)
for claim ownership, strict summary encoding, cross-batch approved memory,
model budgets, and cancellation of paused workflows.

## Ollama diagnosis and optional local smoke test

Ollama is optional. AI Novel Studio never downloads or removes a model. Inspect
the already installed local models and diagnose the loopback service with:

```powershell
ollama list
Invoke-RestMethod http://127.0.0.1:11434/api/tags
```

With the loopback server running, the project page can diagnose Provider
`ollama` using an installed model name. To opt into the structured-output smoke
test, copy an exact model name from `ollama list` and run:

```powershell
$env:AINOVEL_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
$env:AINOVEL_RUN_OLLAMA_TESTS = "1"
$env:AINOVEL_OLLAMA_MODEL = "<installed-model-name>"
.\.venv\Scripts\python -m pytest tests\test_ollama_live.py -v
Remove-Item Env:AINOVEL_OLLAMA_BASE_URL, Env:AINOVEL_RUN_OLLAMA_TESTS, Env:AINOVEL_OLLAMA_MODEL
```

The smoke test contacts only the configured `127.0.0.1` service, performs one
diagnostic and one short JSON-Schema request, and never pulls a model or calls a
cloud endpoint.

## Explicit Qwen opt-in

Qwen uses Alibaba Cloud's OpenAI-compatible Beijing endpoint. After selecting
Qwen on the project page, enter `qwen-flash` in the model-name field. It is a
remote API: AI Novel Studio does not download a
model, and requests may incur external charges. Real requests remain disabled
unless both an API key and `AINOVEL_ALLOW_REAL_QWEN=true` are present.

```powershell
$secureQwenKey = Read-Host "DashScope API key" -AsSecureString
$qwenCredential = [pscredential]::new("unused", $secureQwenKey)
$env:AINOVEL_QWEN_API_KEY = $qwenCredential.GetNetworkCredential().Password
$env:AINOVEL_ALLOW_REAL_QWEN = "true"
$env:AINOVEL_QWEN_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
.\.venv\Scripts\uvicorn ainovel.app:app --host 127.0.0.1 --port 8000
Remove-Item Env:AINOVEL_QWEN_API_KEY, Env:AINOVEL_ALLOW_REAL_QWEN, Env:AINOVEL_QWEN_BASE_URL
```

`DASHSCOPE_API_KEY` is accepted as a fallback; `AINOVEL_QWEN_API_KEY` takes
precedence when both are set. Keep credentials in the process environment, not
in files, logs, screenshots, or the database. Restart an already-running server
after changing environment variables so the process inherits them.

The project-page Qwen diagnosis checks configuration only; it is explicitly not
an online connectivity test. Qwen is requested with JSON Object mode and
thinking disabled. JSON Object mode is not strict schema enforcement, so the
application still validates every result against its Pydantic contract. The
adapter retains a 16,000-token context ceiling and a 4,000-token output ceiling;
the latter is generally too small for this application's full-length chapter
contract, so use Qwen here only for smaller structured steps unless budgets and
product requirements are separately revisited.

Any live smoke validation must be explicitly opted in and limited to one small,
synthetic structured request. It must not create, approve, or publish novel
chapters and must not be part of the default offline test suite.

## Isolated Qwen author planning test

This opt-in author test uses a separate SQLite database at exactly
`D:/ainovel/.worktrees/qwen-adapter/.superpowers/runtime/chapter-test/chapter-test.db`.
The dedicated factory ignores the ordinary `AINOVEL_DATABASE_URL` default and
offers two distinct entries: an independent one-chapter workflow, or a stage
architecture followed by a compact roadmap and rolling batches of at most five
chapters. Generic one-chapter starts remain fixed at one chapter. Both modes use
the test-only Qwen ceilings of 32,000 context tokens and 12,000 output tokens.
It does not download anything. Real Qwen calls require both an API key and
explicit opt-in and may incur charges.

From `D:\ainovel\.worktrees\qwen-adapter`, migrate that exact database, remove
the migration override, securely load the key, and start only on loopback:

```powershell
New-Item -ItemType Directory -Force -Path "D:\ainovel\.worktrees\qwen-adapter\.superpowers\runtime\chapter-test" | Out-Null
$env:AINOVEL_DATABASE_URL = "sqlite+pysqlite:///D:/ainovel/.worktrees/qwen-adapter/.superpowers/runtime/chapter-test/chapter-test.db"
python -m alembic upgrade head
Remove-Item Env:AINOVEL_DATABASE_URL

$secureQwenKey = Read-Host "DashScope API key" -AsSecureString
$qwenCredential = [pscredential]::new("unused", $secureQwenKey)
$env:AINOVEL_QWEN_API_KEY = $qwenCredential.GetNetworkCredential().Password
$env:AINOVEL_ALLOW_REAL_QWEN = "true"
python -m uvicorn ainovel.chapter_test:create_chapter_test_app --factory --host 127.0.0.1 --port 8001
```

Open [http://127.0.0.1:8001/chapter-test](http://127.0.0.1:8001/chapter-test),
then follow the explicit gates:

The default “三层大纲规划” form requires a “总剧情大纲” for the whole book and a
“阶段大纲” for the current plot stage, in addition to setting/style and the
provisional ending. “单章大纲（可选，当前阶段第一章）” is optional: leave it empty
for automatic chapter subdivision, or supply instructions for that stage's
first chapter only. Chapter title/goal/hook suggestions are saved only when the
chapter outline is supplied. Each outline field is limited to 12,000 characters.
The whole-book, stage, and optional chapter inputs are stored as separate
parent-child outline nodes; the provisional ending remains under the book.
Setup creates the
project, approved inputs, and stage atomically without a model call. On the
stage page, separately create the frozen roadmap proposal, explicitly generate
it, approve it, and start each 1–5 chapter batch. Plans and bodies retain their
separate author approvals; a later batch is unavailable until the current body
batch is approved and reconciled.

Roadmap proposals freeze the hierarchy; batch planning and writing receive the
whole-book and stage constraints, with the optional first-chapter hint attached
only to its selected node. Later chapters and batches do not inherit that hint
as a global instruction. Required context is never silently truncated: requests
that exceed the existing token budget pause before a model call. Model prompts
respect upper-level constraints, but do not guarantee semantic consistency;
authors must check the three levels before approving a roadmap or batch plan.
The confirmed-input and stage pages display the submitted hierarchy. Reusing a
legacy stage input keeps its stage text without inventing a whole-book outline;
legacy stage/single-chapter submissions and existing snapshots remain supported.

For “独立单章测试”:

1. Enter the project setting/style, provisional ending, and first-chapter
   outline; check the author confirmation and create the workflow. This setup
   step performs no model call.
2. On the workflow page, click “生成章节计划” to generate a plan, inspect it,
   and explicitly approve or reject it.
3. After approval, click “生成正文” to generate, summarize, and
   review exactly one 4,500–6,000-visible-character candidate chapter.
4. Read the full candidate body and visible count before using the existing
   candidate-batch approval or rejection controls. Nothing is approved or
   published automatically.

New single-chapter forms and reused-input forms enable the v2 short-draft repair
and coverage-check option by default. Explicitly unchecking it selects legacy v1;
existing workflows and legacy submissions without the option remain unchanged.
The confirmed-input view has a CSRF-protected “reuse old input” action that only
prefills a new setup form; it never mutates, upgrades, or retries the source
workflow. v2 can add at most two repair calls after the first draft, remains
subject to the workflow call/Token budgets and every author gate, and offers no
guarantee of literary quality.

The project page links to a full chapter preview and recent generation history,
including cancelled workflows. An empty manual batch is labeled as having no
body; creating it never generates text. Review submission stays disabled until
all planned chapters meet the existing length checks. Diagnostic, budget, and
audit details are collapsed; chapter bodies remain visible in the reading view.

Response failures keep the existing `provider_protocol` category and bounded
retry behavior, but new failures include an allowlisted reason in their detail:
truncation, refusal, JSON/envelope/metadata, schema, chapter length, literal
goal/hook coverage, repeated paragraphs, or chapter order. Length failures show
the visible character count. The workflow page shows each failed attempt.
Diagnostics exclude response text, submitted prose, SDK errors, and secrets;
only fixed explanations and validated counts are stored. The first failing
check is reported; it is not a claim that other checks passed. Older generic
records cannot be reconstructed and are labeled accordingly. This change does
not reset attempts, relax validation, or retry existing work automatically.

The test verifies orchestration, budgets, persistence, validation, and author
approval boundaries. It makes no claim that actual literary quality has been
tested. Stop the server before clearing credentials, then run:

```powershell
Remove-Item Env:AINOVEL_QWEN_API_KEY, Env:AINOVEL_ALLOW_REAL_QWEN -ErrorAction SilentlyContinue
```

## Explicit OpenAI opt-in

Real OpenAI requests are disabled unless both the opt-in and an API key are
present. The following PowerShell reads the key without echoing it and keeps the
server loopback-only. Real requests may incur API charges.

```powershell
$secureOpenAIKey = Read-Host "OpenAI API key" -AsSecureString
$openAICredential = [pscredential]::new("unused", $secureOpenAIKey)
$env:AINOVEL_OPENAI_API_KEY = $openAICredential.GetNetworkCredential().Password
$env:AINOVEL_ALLOW_REAL_OPENAI = "true"
.\.venv\Scripts\uvicorn ainovel.app:app --host 127.0.0.1 --port 8000
Remove-Item Env:AINOVEL_OPENAI_API_KEY, Env:AINOVEL_ALLOW_REAL_OPENAI
```

Do not place credentials in the database, command history, README, screenshots,
or logs. If either environment variable is absent, OpenAI remains unavailable
without making application startup fail.

## Visual model profiles (local deployment only)

Open **模型接口配置** (`/model-profiles`) to enter a name, connection type,
Base URL, password-style API key, exact model ID and capability limits. This uses
OpenAI-compatible Chat Completions with JSON objects, not the legacy OpenAI
Responses adapter. Existing environment Qwen and Fake/demo choices remain.
Remote profiles require HTTPS and a key; explicitly selected local profiles
allow only loopback destinations and may omit the key. No key-file uploads,
custom headers, URL tokens or proxy settings are supported.

Saving and **检查配置** perform local validation without DNS or provider calls.
**获取模型列表** and **测试连接** each require an explicit POST confirmation.
The connection test sends only a short synthetic prompt and may cost money.
List failure leaves manual model entry usable; a listed model does not establish
its capabilities. The pages use `Cache-Control: no-store`, local scripts and
escaped text. Password fields are never repopulated, including validation errors.
The key is never placed in browser storage, session cookies or a URL. Forms
accept bounded URL-encoded bodies only; multipart and files are rejected.

The browser necessarily sends the entered key once to the local backend. Keys
are encrypted with Windows current-user DPAPI in the separate credential vault
at `.superpowers/runtime/model-profiles/credentials.db`; the application database
contains opaque references and public configuration metadata. This is coupled to
the Windows account and device: copying the vault to another account is not a
portable credential backup. Non-Windows or protection failures fail closed;
there is no plaintext fallback. Do not include the credential vault in source,
ordinary novel exports or diagnostic bundles. Existing environment keys are
never imported automatically.

On an authorized call, the selected provider receives its API key and the novel
context needed for that call. Check the displayed normalized destination and
model before confirming. Same-account malware, administrators, a compromised
browser and a malicious authorized provider are outside this protection boundary.
The process briefly decrypts a key; provable memory erasure is not promised.
Do not put secrets into ordinary names, model IDs or novel prose. Keep the web
server listening on loopback only; this is not a public multi-user service.

Single-chapter and hierarchical setup, project workflow starts and stage proposals
can select an exact profile version. Novel dispatch requires destination/model
consent. Stage batches inherit the approved roadmap binding; to change providers,
create and approve a new proposal. Revisions create new endpoint/model/credential
versions and never silently change existing tasks. Same-target key reuse requires
an explicit checkbox; changing target requires entering a new key if the old
configuration had one. Keyless local-to-local changes can remain keyless.
The profile detail page has separate current and historical version controls.

Disabling a version blocks its later dispatches. Revoking a profile destroys its
credentials while retaining historical public metadata and shows historical
workflow/roadmap counts plus a separate active-workflow count. A request already
admitted to transport or in progress may finish; revocation is not instantaneous
cancellation and cannot recall sent content or erase earlier backups. Subsequent
bound calls pause without falling back to environment defaults.

Remote address checks reject nonpublic IPv4/IPv6 destinations and mixed DNS answers;
connections pin validated addresses while preserving Host/SNI/TLS checks. Local
mode is loopback-only, not arbitrary private LAN access. Redirects, environment
proxies and implicit retries are disabled. Limits: names 120, URLs 2048, exact
model IDs 255 and keys 8192 characters; keys are printable ASCII without whitespace.
Context is at most 32000 tokens; output is at most 12000 and no greater than context.
Model lists are capped at 1 MiB / 200 unique IDs; generation at 2 MiB; synthetic
tests at 64 KiB / 128 output tokens. Connect timeout is 10 seconds and total calls
are bounded by 180 seconds or a lower workflow limit. Existing chapter-length,
total-call/token budgets, local structure validation and author approvals still
apply; configuring a model does not guarantee usable chapter output.

Offline acceptance injects a synthetic vault and compatible transport. It exercises
save/list/select/plan/approve/write/approve, revision isolation and revoke pause,
and scans database contents, pages, logs, snapshots, audit, artifacts and serialized
official chapter fields for a sentinel key. Selector JavaScript is executed under
Node separately; that is not a browser layout test. Before any real testing-database
upgrade or restart, obtain authorization, verify no running calls, and create a
consistent SQLite backup. No real key or live endpoint is needed by the default suite.
