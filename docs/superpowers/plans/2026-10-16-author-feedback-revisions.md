# Author Feedback Revisions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task in this session, followed by an independent final review. Use superpowers:subagent-driven-development only if the author changes the execution choice. Steps use checkbox syntax for tracking.

**Goal:** 作者可根据驳回意见修订本批计划或选定候选章节，保留旧版本并重新审批。

**Architecture:** 新增修订请求关联新的 GenerationWorkflow，不重启旧终态工作流。原有模型适配器、步骤执行器及审批继续负责生成；独立修订服务负责来源验证、占用交接、输入快照和差异。正文修订通过显式继承已批准计划及复用未选章衔接现有执行流程。

**Tech Stack:** Python 3.14、FastAPI、SQLAlchemy、Alembic、Pydantic、Jinja、现有轻量 JavaScript/CSS、pytest。

**Spec:** `docs/superpowers/specs/2026-10-16-author-feedback-revisions-design.md`（已获作者确认，文档提交 af0e2ee）。

## Global Constraints

- 旧内容不覆盖，修订结果必须再次经过作者确认。
- 已批准为官方正文或已发布的章节不进入此功能；不得回滚、覆盖正式内容。
- 作者选择本批章节（至少一章，最多当前批次五章）；默认全批选中。
- 保留 4500–6000 可见字符规则及既有有限短稿修补限制。
- 保存、预览、查看差异、批准均不调用模型；只有明确启动或继续执行触发调用。
- 不拼接所有历史拒绝原因或整部小说。
- 本功能不提高当前模型、输入输出或超时默认配置，不切换模型、不引入并发模型调用。
- 额度错误不自动重试，超时用量未知保留未知；显式重试沿用计数，不无限循环。
- 修订不新增故事进度；审批新候选批次时只推进一次。
- 模型网络请求必须在本地事务提交之后执行。
- 不更换测试框架、不引入重量级依赖；真实模型测试需单独授权。
- 当前工作树已有未提交功能，执行前记录基线；不得清理、重置或混入无关改动。

## Review Focus

1. 两个浏览器标签同时批准原稿和启动修订：只有一个成功，不能产生两份活动候选（Task 2）。
2. 提交成功但响应丢失后重复点击：返回同一个工作流，不重复模型请求（Tasks 2、6）。
3. 修改第一章但不修改第二章，导致承接矛盾：旧第二章不被暗改，整批审核拦截并要求作者决定范围（Task 4）。
4. 继承计划时误伪造作者批准或绕过版本检查：保留来源批准证据，过期立即停止（Tasks 2、4）。
5. 历史驳回存在原因但源内容丢失，或原因属于另一批次：不得补造原文或带入错误原因（Tasks 1、5）。

## 工作区与验证约定

- 现有工作区：`D:/ainovel/.worktrees/qwen-adapter`，分支 `codex/qwen-adapter`；执行时先重新核对状态和适用 AGENTS.md，复用此工作区，不复制/丢弃现有未提交功能。
- Python：`D:/ainovel/.worktrees/phase2-orchestration-context/.venv/Scripts/python.exe`；设置 `PYTHONPATH=D:/ainovel/.worktrees/qwen-adapter/src`、`PYTHONIOENCODING=utf-8`。
- 下文 `python -m pytest` 指上述解释器；不同测试运行使用不同 basetemp，禁止并发共享 pytest 临时目录。
- 新测试共用 `tests/revision_support.py`：由现有项目、工作流、FakeProvider 夹具建立待审批计划、待审候选及已驳回来源；不是通过改生产类添加测试钩子。所有故事与意见使用合成文本。
- 每项遵循 RED → 最小实现 → GREEN；提交仅选择本任务文件/补丁，先检查暂存差异，不使用 `git add .`。不自动推送或合并。

## 文件职责

| 文件 | 职责 |
|---|---|
| `models/author_revision.py`、`agents/revision_contracts.py` | 修订持久化、输入/输出 DTO |
| `services/author_revisions.py` | 草稿、来源、状态同步、启动事务、修订链用量 |
| `services/revision_context.py` | 必需输入、来源哈希、请求预算 |
| `services/revision_diff.py` | 计划字段与正文纯文本差异 |
| `agents/revision_prompts.py` | v1/v2 与剧情点合同兼容的修订提示词 |
| `web/revision_routes.py`、修订模板 | 表单、预览、启动、差异入口 |
| 既有 workflows/batches/stages/orchestrator | 仅必要事务、继承计划、复用章和阶段进度衔接 |

路径均相对于 `src/ainovel/`，迁移和测试见各任务。

## Task 1: 修订来源、草稿及兼容迁移

**Files:** 新增 `src/ainovel/models/author_revision.py`、`src/ainovel/agents/revision_contracts.py`、`src/ainovel/services/author_revisions.py`、`alembic/versions/0013_author_revisions.py`、`tests/revision_support.py`、`tests/test_author_revision_sources.py`、`tests/test_author_revision_migration.py`；修改 `models/__init__.py`、`db.py` 和固定 schema head 的既有测试。

**Interfaces:**
- `RevisionDraftInput(BaseModel)`: `kind: Literal['plan','content']`, `source_workflow_id: str`, `source_batch_id: str | None`, `chapter_ordinals: list[int]`, `feedback: str`, `changes_plan: bool`；禁止额外字段。
- `AuthorRevisionService(session).create_draft(project_id: str, data: RevisionDraftInput, actor: str) -> AuthorRevision`。
- `update_draft(revision_id: str, data: RevisionDraftInput, expected_revision: int, actor: str) -> AuthorRevision`。
- `source_view(project_id: str, source_workflow_id: str, source_batch_id: str | None) -> RevisionSourceView`；DTO 提供计划、章原文、原驳回原因、允许操作和阻断原因，不带密钥。

- [ ] 写测试 `test_rejected_source_prefills_only_own_reason`：原因等于该 PlanDecision/批次审计原因；其他批次的“删除结局”不得出现；源缺失时抛明确来源错误。
- [ ] 写参数测试：空意见、空/重复/跨批章节、6 章、错项目、官方章均拒绝；保存草稿后 provider.requests 为 `[]`，原状态/内容哈希不变。
- [ ] 运行 `python -m pytest tests/test_author_revision_sources.py -v`，确认因缺少功能失败。
- [ ] 实现 AuthorRevision 表：来源外键、父修订 ID、来源/冻结 JSON 快照及 SHA256、意见、范围、kind、状态、作者、revision、唯一 nullable child_workflow_id、唯一启动令牌、时间。状态为 DRAFT/PREPARED/RUNNING/PAUSED/AWAITING_REVIEW/APPROVED/REJECTED/CANCELLED；只有 DRAFT 可编辑。
- [ ] 同一迁移新增 AuthorRevisionRun 回执表：revision_id、唯一 request_token、expected_workflow_revision、状态 CLAIMED/FINISHED/UNCERTAIN、开始/结束时间；用于持久化每次显式 run 的防重令牌，不存密钥或重复正文。
- [ ] 草稿意见最大 16000 字符（首版 UI 安全限制，不代表 Token），空白 trim；原文按既有存储读取，不另行截断。修订源、范围、意见修改须清空旧预算预览。计划模式范围为整批，正文模式范围为选择章。
- [ ] 迁移接在 `0012_memory_scope_repair` 后，只新增表/必要索引；有修订记录时拒绝降级。迁移测试在旧版本样本上验证旧字段逐行不变及外键完整。
- [ ] 运行新增来源/迁移测试与 `tests/test_orchestration_schema.py`，通过后提交 `feat: persist author revision drafts and provenance`。

## Task 2: 原子交接、幂等启动及基线保护

**Files:** 修改 `services/author_revisions.py`、`services/workflows.py`、`services/batches.py`、`services/stages.py`；新增 `tests/test_author_revision_start.py`。

**Interfaces:**
- `prepare(revision_id: str, expected_revision: int, actor: str, *, submission_token: str) -> GenerationWorkflow`：只做本地事务，不调用模型，冻结预算并建立关联任务。
- `sync(revision_id: str) -> AuthorRevision`：根据关联工作流和审批证据更新修订状态，不执行生成。
- `claim_run(revision_id: str, request_token: str, expected_workflow_revision: int) -> bool`：事务内写入运行回执，仅首次有效请求返回 True；重复令牌返回 False 并展示已有状态。
- 新增内部 `_start_in_transaction(...) -> GenerationWorkflow`、`_reject_plan_in_transaction(workflow_id, reason, actor) -> GenerationWorkflow`、`_reject_in_transaction(batch_id, reason) -> WritingBatch`；参数沿用相应既有 public 方法，内部只 flush，旧 public 方法仍负责 commit/rollback。

- [ ] 测试 `test_prepare_rolls_back_source_rejection_on_create_failure`：构建新任务失败后原任务/批次仍待审批，active ID 未变，新增修订工作流数为 0。
- [ ] 测试 `test_prepare_replay_returns_same_child`：相同 token 两次 prepare 得到同 ID，子工作流数为 1，provider 请求为 0；不同 token 的同一冻结请求不创建第二个子任务。
- [ ] 两个 session 竞争批准/prepare，仅一个成功；不同修订草稿争同一源时仅一个占有项目。测试来源哈希、设定、大纲、阶段进度及记忆策略任一变更均拒绝启动。
- [ ] 运行 `python -m pytest tests/test_author_revision_start.py -v`，观察预期失败。
- [ ] 最小提取现有事务内部操作；prepare 按既有服务一致的锁序/CAS 验证项目、源任务、源批次与版本，原子结束源、建立子任务、复制同批阶段 slot 绑定与记忆策略引用；源已拒绝时不重复写拒绝记录。
- [ ] 从正文页选择“先修改计划”时，拒绝的是源候选批次并同步结束源工作流，不调用仅允许待审批计划的 reject_plan，更不撤销历史计划批准；新任务重新规划并等待新批准。
- [ ] 子任务继承源模型配置版本、生成合同和角色预算；当前模型权限/能力重新验证，不静默改模型。链级 known usage 与 unknown 标记留给 Task 5 展示。
- [ ] 将衍生任务设为可执行状态，网络执行仅在事务提交后由显式 run 操作调用既有 orchestrator；PREPARED 不意味着模型已接收。重复启动只返回任务链接，不自动 run。
- [ ] 运行新增测试与 `tests/test_workflows.py tests/test_batches.py tests/test_stages.py`，通过后提交 `feat: atomically prepare revision workflows`。

## Task 3: 计划修订输入、合同与批准门禁

**Files:** 新增 `agents/revision_prompts.py`、`services/revision_context.py`、`tests/test_plan_revision_execution.py`；修改 `services/prompts.py`、`workflows/orchestrator.py`、`services/author_revisions.py`。

**Interfaces:**
- `build_revision_input(session: Session, workflow_id: str, role: str, ordinal: int | None) -> dict[str, object] | None`：普通任务返回 None；修订返回有类型标记的原文/意见/约束对象。
- `revision_prompt(role: str, generation_version: int, planning_format: str | None) -> str`；使用已有结果合同，不放宽必填字段。

- [ ] FakeProvider 测试实际 request 中包含 `feedback='保留结局，降低第一章信息密度'` 和原计划，其他旧轮意见不出现；返回新计划后状态为 AWAITING_PLAN_APPROVAL，写作请求数为 0。
- [ ] 测试批准新计划后写作输入引用新计划工件，旧计划哈希不变；v1/v2/剧情点批次各有一个完整分支样例。
- [ ] 测试大输入超预算时请求数为 0，原文和意见未截断；timeout usage=None、quota 无自动再次请求。
- [ ] 运行 `python -m pytest tests/test_plan_revision_execution.py -v`，确认失败，再实现调用前输入附加和预算重算。意见/原文计入完整请求而非在校验预算后追加。
- [ ] 冻结专用提示词快照，区分作者约束与候选素材；沿用已有有限重试，不引入“格式错误再额外请求”路径。
- [ ] 运行新增测试及 `tests/test_scoped_workflow_requests.py tests/test_prompts.py`，通过后提交 `feat: revise batch plans using author feedback`。

## Task 4: 选章修订、原文复用与整批检查

**Files:** 修改 `services/author_revisions.py`、`services/revision_context.py`、`workflows/orchestrator.py`、`services/workflows.py`、`services/stages.py`；新增 `tests/test_content_revision_execution.py`。

**Interfaces:**
- `inherit_approved_plan(revision_id: str, child_workflow_id: str) -> None`：只在 prepare 事务内创建计划工件副本及显式 inherited 批准来源审计；不伪造新的作者批准决定。
- `reusable_chapter(session: Session, workflow_id: str, ordinal: int) -> WorkflowArtifact | None`：只返回未选中且源哈希/批准计划/基线有效的正文；普通及选中章返回 None。
- 既有写作门禁增加“有效继承证明”路径，源计划批准 ID、工件哈希及子绑定全部匹配才允许跳过重新规划。

- [ ] 写三章样例只修订第 1 章：writer 请求 ordinal 仅 `[1]`，新批第 2/3 章 body 哈希等于旧值；摘要按新顺序形成，整批 reviewer 至少执行一次，全部调用记入预算。
- [ ] 第 1/3 章选中测试：第 3 章输入的衔接信息来自修订后第 1 章与原第 2 章，不混入旧第一章摘要。
- [ ] 模拟 reviewer 指出第 2 章承接冲突：不改第 2 章，不自动扩大范围、不自动发布；保留审核问题供作者决定下一轮范围。
- [ ] 测试伪造/缺失 inherited 证据不能写作；`changes_plan=True` 的正文请求必须走计划修订并重新批准、整批生成，不能套用未选章复用路径。
- [ ] 运行 `python -m pytest tests/test_content_revision_execution.py -v` 看失败；实现未选章的显式来源复用，不制造 ModelAttempt 或伪造模型 usage；继续现有长度/覆盖/摘要/审核步骤，v1/v2 规则不变。
- [ ] 测试批准新候选后 stage.confirmed_chapters 仅增加本批章数，重复批准不再增加；旧批不能批准，小说正式章节编号连续且无重复。
- [ ] 运行新增测试及 `tests/test_plot_point_stages.py tests/test_stage_two_acceptance.py tests/test_batches.py`，通过后提交 `feat: revise selected candidate chapters safely`。

## Task 5: 差异页、独立入口和真实状态

**Files:** 新增 `services/revision_diff.py`、`web/revision_routes.py`、`web/templates/revision.html`、`web/templates/revision_diff.html`、`tests/test_author_revision_web.py`；修改 `app.py`、`web/workflow_routes.py`、`web/routes.py`、`templates/workflow.html`、`templates/batch.html`、`static/workspace.css`。

**Interfaces:**
- `revision_diff(session: Session, revision_id: str) -> dict[str, object]`：计划逐字段 before/after，正文逐章文本行差异及 reused 标记，不返回拼接 HTML。
- `chain_usage(revision_id: str) -> dict[str, object]`：known_input/known_output/model_calls/usage_complete，去重源与各子任务，不能把未知显示为零。
- 新 GET `/workflows/{id}/revisions/new`、`/batches/{id}/revisions/new`、`/revisions/{id}`、`/revisions/{id}/diff`。
- 新 POST `/projects/{id}/revisions`（草稿）、`/revisions/{id}/edit`、`/revisions/{id}/prepare`、`/revisions/{id}/run`；prepare 不调用模型，run 校验明确外发同意后复用现有执行器。保存→核对范围/预算→生成修订版的按钮顺序不可省略。
- run 必须提交 request_token 与 expected_workflow_revision；claim_run 成功才派发执行。已领取后进程中断且结果未知时标为 UNCERTAIN，由作者核对后用新令牌显式继续，不能承诺供应商侧 exactly-once 或自动重放。

- [ ] 路由测试保存草稿/查看diff请求数均 0；缺CSRF、错项目、缺外发同意均拒绝；双POST不重复调用；422回显作者意见和选章。
- [ ] 测试既有驳回历史准确预填；缺源显示不可修订且无启动按钮；已批准正文无修订执行入口。
- [ ] 测试意见和正文含 `<script>` 时输出转义；旧/新版本分别可见；差异页跳往既有计划/正文审批流程，不另建绕过审批入口。
- [ ] 运行 `python -m pytest tests/test_author_revision_web.py -v` 看失败，再实现服务端条件显示、范围/费用确认、显式 prepare/run 两阶段、真实暂停原因和调用预算。
- [ ] 页面保留“驳回并结束（只记录原因，不自动修改）”；运行中禁止再次启动，失败显示明确继续/重新核对操作。复用已有工作台样式，不新增浏览器本地正文存储。
- [ ] 跑新增 Web 测试与 `tests/test_workflow_web.py tests/test_web.py`；浏览器仅用合成数据库检查长文本、390/900/1440px、无脚本表单和键盘焦点。提交 `feat: expose reviewed feedback revision actions`。

## Task 6: 全链路验收、迁移演练与部署

**Files:** 新增 `tests/test_author_revision_acceptance.py`、`docs/author-feedback-revisions.md`；必要时更新 schema 验收测试，禁止为通过测试放宽业务保护。

- [ ] 先写验收：创建计划→意见修订→批准→生成→选章修订→比对→批准；断言原计划/原文不变，真实 FakeProvider payload 含意见，正式章与阶段进度只推进一次。
- [ ] 写重启恢复与响应丢失测试：已有 child/attempt 时重放prepare/run不能重复派发；暂停后重试沿用调用与修补计数，不自动重新执行失败网络请求。
- [ ] 运行 `python -m pytest tests/test_author_revision_acceptance.py -v`，修复仅本功能缺口，然后运行全套 `python -m pytest -o addopts='' -q --strict-markers --basetemp=.superpowers/revision-final-tmp`，保留结果日志。
- [ ] 在临时数据库副本演练 0012→0013，逐表验证旧列内容一致、外键检查通过；有修订记录降级必须失败。编写备份恢复及作者操作说明。
- [ ] 按既定方式作一次独立最终审查；修复 Critical/Important 后重跑受影响测试和全套测试，列明任何尚未验证项。
- [ ] 测试及审查通过后检查现有测试服务无执行中的请求，备份现有 DB，再按既有迁移入口升级并重启。若有活动模型请求，不终止或抢占，报告等待/部署条件。
- [ ] 只读检查旧工作流与新修订入口 HTTP200；不替作者驳回、不启动真实修订、不改变现有小说状态。记录版本与备份路径后交付。
- [ ] 核对本功能提交范围；不自动推送/创建 PR。部署失败先保留日志，服务停止后按已验证备份路径恢复，不删除数据库。

## 自审映射与执行确认

- 规格 1–4：Tasks 1–2、5；规格 5–6：Tasks 3–4；规格 7：Task 4；规格 8–9：Tasks 5–6。
- Review Focus 五项分别落在来源、竞争、门禁、执行及路由测试中。
- 复用既有执行服务，不新增第二套 Provider。修订请求状态由 sync 对齐执行结果；审批历史不可覆盖。
- 执行方式保留作者此前选择：本会话顺序实施，最后独立审查。
- 计划待作者审阅确认后才进入实施；本文件不代表代码、迁移或部署已经完成。
