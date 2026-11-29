# Global Memory Repair Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 支持全局事实，并在不再次调用模型的前提下修订本次隔离候选，进入作者审核流程。

**Architecture:** 在现有契约和检索链路增加独立 scope，旧数据维持旧语义。人工修订以独立记录保存，通过有效候选解析器接入现有预览和合并；不把失败模型尝试改成成功，不复用人工结果作为模型缓存。

**Tech Stack:** Python、Pydantic、SQLAlchemy、Alembic、FastAPI/Jinja、SQLite、pytest。

**Spec:** `docs/superpowers/specs/2026-10-03-global-memory-repair-design.md`

## Global Constraints

- 保持 600 秒超时，不改模型、重试和输出预算；无新的真实模型调用。
- 不修改旧记忆卡、任务请求快照、失败尝试、隔离原始数据及已记录用量。
- 全局不等于公开，保留章号、reveal_from、audience 和预算保护。
- 本会话顺序实施，最后独立审查；保留工作区此前未提交改动，不擅自推送或合并。
- 本次仅建议第 7 条增加 scope=global；正式导入及批准必须由作者确认。

## Review Focus

- 旧卡缺 scope：比较与锁定保护必须规范化，不能误判所有旧条目被修改（任务 1）。
- 全局秘密及全局超预算：不能因为全局范围提前泄露或静默截断（任务 2）。
- 旧失败尝试晚提交：不能覆盖新尝试/运行任务/新来源（任务 3）。
- 人工修订被下一任务缓存复用：必须保持模型缓存只含原始成功结果（任务 3）。
- 恶意候选内容与超大表单：输出转义、大小限制、CSRF 与归属检查（任务 4）。

## Task 1：范围契约与持久化兼容

**Files:** 修改 `src/ainovel/agents/memory_contracts.py`、`memory_extraction_contracts.py`、`src/ainovel/models/story_memory.py`、`src/ainovel/services/story_memory.py`、`memory_extraction_merge.py`、`memory_extraction_sources.py`、`src/ainovel/db.py`；创建 `alembic/versions/0012_memory_scope_repair.py`；测试 `tests/test_memory_scope.py`。

**Interfaces:** `MemoryEntryInput.scope` 和 `ExtractionEntry.scope` 为 global/local；缺省按 kind 兼容推导，rule+local 拒绝。`StoryMemoryEntry.scope` 持久化相同语义。旧卡 JSON 不回写，比较使用规范化副本。

- [ ] 新增测试：缺省 rule→global、fact→local；显式 global fact 通过、rule local 拒绝；无范围 local 仍报 memory_scope_missing；旧锁定卡规范化后无伪差异。
- [ ] 运行 `python -m pytest tests/test_memory_scope.py -q`，记录预期 RED。
- [ ] 实施字段、校验、持久化及序列化；迁移回填 SQL 行的 scope，保留卡 JSON；更新 schema head 测试。降级若有不能表达的全局非 rule 内容则拒绝丢失数据。
- [ ] 提取提示词明确类型与范围区别；新任务规则版本升级，旧快照不修改。
- [ ] 同一命令验证 GREEN，补迁移升级、拒绝有损降级测试；记录任务 diff，暂不混入已有改动提交。

## Task 2：审批与写作检索一致性

**Files:** 修改 `src/ainovel/services/scoped_context.py`、`story_memory.py`、`src/ainovel/web/memory_routes.py`、`templates/memory.html`、`templates/memory_extraction_diff.html`；测试 `tests/test_memory_scope.py`、`tests/test_scoped_context_selection.py`、`tests/test_scoped_context_budget.py`。

**Interfaces:** 保留 `ScopedContextService.select(...)` 接口；全局事实入选 reason=global_fact，rule 保留 global_rule；依然先执行时间和知晓过滤。

- [ ] 新增测试：无剧情点的 global fact 被选为必需记忆；相同 local fact 拒绝；尚未揭示内容不得提前进入正文可叙述资料；全局必需内容超预算产生阻塞。
- [ ] 运行上述三个测试文件确认新增测试 RED。
- [ ] 调整审批、检索、上下文层级、晋升/序列化及手工表单；差异显示 scope，保留手工 JSON 往返字段。
- [ ] 运行同组测试确认 GREEN，并覆盖旧工作流无 scope 的原有行为。

## Task 3：隔离候选本地修订服务

**Files:** 新增 `src/ainovel/services/memory_extraction_repair.py`、`tests/test_memory_extraction_repair.py`；修改 `src/ainovel/models/memory_extraction.py`、`models/__init__.py`、任务 1 的 0012 迁移、`services/memory_extraction.py`、`memory_extraction_merge.py`。

**Interfaces:** `MemoryExtractionRepairService.preview(job_id: str, attempt_id: str, edited_result: dict) -> dict` 返回 before/after、blockers、fingerprint；`apply(job_id: str, attempt_id: str, expected_revision: int, expected_fingerprint: str, edited_result: dict, actor: str) -> str` 返回修订 ID。新增不可变修订记录关联 job/chunk/attempt，保存 result、原候选指纹、修订前后指纹和 actor/time。

- [ ] 新增测试：合法修订零 provider 调用；失败 attempt 和 rejected_result/usage 不变；重复旧提交安全拒绝且不新增修订；无正式卡产生；无效范围仍拒绝。
- [ ] 新增参数化保护测试：跨项目、非最新尝试、来源过期、revision 过期、任务 RUNNING/CANCELLED/MERGED、作者锁定及伪造引用均拒绝；覆盖缺口/unresolved 仍阻塞合并。
- [ ] 运行 `python -m pytest tests/test_memory_extraction_repair.py -q` 确认 RED。
- [ ] 实施事务内锁与再次检查、完整校验、不可变修订记录及审计；有效候选优先读取当前合法修订，否则只认原 SUCCEEDED/REUSED 结果。原 chunk FAILED 状态不伪改；推进逻辑识别已修订块完成，全部完成进入 NEEDS_REVIEW，否则保持 PAUSED 供显式后续操作。
- [ ] 缓存查询保持只复用原成功块，不读取修订记录。确认修订完成块不会被下一次 step 再次调用模型。
- [ ] 测试 GREEN，并增加新 prepare 不复用人工修订的回归断言。

## Task 4：作者修订页面与差异确认

**Files:** 修改 `src/ainovel/web/memory_extraction_routes.py`、`templates/memory_extraction.html`；创建 `templates/memory_extraction_repair.html`、`tests/test_memory_extraction_repair_web.py`。

**Interfaces:** GET `/memory-extractions/{job_id}/repair/{attempt_id}` 展示编辑副本；POST 同路径 `/preview` 仅本地校验与差异预览；POST 同路径 `/apply` 需要确认、project_id、revision、fingerprint 与 CSRF，成功返回既有 diff 页。

- [ ] 新增页面测试：按钮只对适用候选出现；预览不写正式数据；确认后保留原失败记录；GET/POST 均零模型调用；转义 script 文本、跨项目和 CSRF 拒绝。
- [ ] 新增 UTF-8 JSON 超过 262144 字节拒绝测试；缺少候选/旧任务没有隔离数据时明确不可恢复。
- [ ] 运行 `python -m pytest tests/test_memory_extraction_repair_web.py -q` 确认 RED。
- [ ] 实施页面，显示“只修订返回内容，不调用模型”，scope 用“全书适用／局部适用”，保留正文和引用编辑；服务端不静默采用建议。
- [ ] 运行上述测试及 `tests/test_memory_extraction_web.py`、`tests/test_memory_web.py` 确认 GREEN。

## Task 5：完整验证、独立审查及本次恢复

**Files:** 更新 `docs/scoped-story-memory.md`；本地部署脚本放忽略的 `.superpowers/runtime/`，不得提交数据库/候选原文/密钥。

- [ ] 运行完整 `python -m pytest -q`；记录通过/失败/跳过及警告，失败先修复。
- [ ] 最后独立审查范围契约、状态机、人工修订缓存隔离与安全边界；修复问题后重跑相应测试和全套。
- [ ] 只读确认线上最新候选及任务无运行调用，备份 DB 后升级并部署；迁移检查旧表数据、完整性和外键。
- [ ] 读取当前 17 条隔离候选，在内存副本仅对第 7 条增加 scope=global，运行完整本地校验；不替作者 apply/merge/approve，不承诺无其他阻塞。
- [ ] 打开修订页面，交付操作说明与本地验证结果。保持 600 秒；真实模型生成符合率注明未验证。作者再确认差异后才能导入。

## 验证环境

工作目录 `D:/ainovel/.worktrees/qwen-adapter`；Python `D:/ainovel/.worktrees/phase2-orchestration-context/.venv/Scripts/python.exe`；`PYTHONPATH=D:/ainovel/.worktrees/qwen-adapter/src`。实施前重新核对 git 状态、schema head 和运行任务，不覆盖会话外新增变动。

## 自审

设计要求已分别映射任务 1–5；原始结果与修订结果分离，审阅与批准分离，模型缓存与人工修改分离。新增 schema 与修订记录合并于一次迁移。执行方式沿用作者此前指定的“本会话顺序实施，最后独立审查”；待作者审阅本计划后实施。
