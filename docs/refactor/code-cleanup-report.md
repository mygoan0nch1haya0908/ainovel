# 冗余代码清理与技术债务报告

## 已落地的批次

| 分类 | 文件和职责 | 处置依据与影响 | 验证 |
| --- | --- | --- | --- |
| DELETE | `src/ainovel/services/context.py` 的 `SemanticRetriever` | 无实现、注册、实例化或运行调用。仓内引用来自早期规划文档。删除未实现的接口及独占导入 | 查生产、测试、脚本与迁移的引用。运行 FTS 上下文与编排测试 |
| MERGE | `services/workflows.py`、`workflows/orchestrator.py`、`services/scoped_context.py` 的步骤到角色、产物名映射 | 请求元数据、快照选取和产物验收原本各引用重复表。一处定义取代两份重复表，所有消费者直接取同一来源 | 比对键和值。运行编排、上下文、Prompt 快照、范围修稿和分段批准测试 |
| SIMPLIFY | `services/context.py` 的 `ContextIndexService.search` | 原先查出 FTS 命中 ID，再去查源记录，并在 Python 重排。现由同一条 SQL 联表取回按原顺序排列的 ORM 记录，保留当前会话范围校验 | 同一有命中用例实测 2 条降为 1 条，排序、筛选、隔离和未刷新的归档结果检查通过 |
| SIMPLIFY | `tests/test_foundation_acceptance.py`、`tests/test_orchestration_schema.py` 的迁移头断言 | 测试常量写的是 0016，当前迁移脚本已是 0017。从独立迁移脚本图取真实头版本，和应用及数据库版本对照 | 修改前 4 项失败，修改后 4 项通过。保留 schema 核对、升降级、环境变量优先级和备选路径不存在的断言 |
| 修复审计发现 | `pyproject.toml`、`tests/test_packaging.py` 的模板资源 | Jinja 动态加载的两个子模板在源码运行时存在，但旧 wheel 遗漏。增加嵌套模板的打包规则和验证 | 构建前后 wheel。从 wheel 中的模板验证两个引用图，扩展现有打包测试 |

代码和打包提交 `31048ed`。迁移测试治理提交 `626f0c8`。全文检索查询合并提交 `a521589`。均基于 Git 基线生成定向补丁，工作树里此前的其余改动留在原位。

## 待处置及退出条件

| 分类与优先级 | 涉及正常调用链 | 证据、风险及下一步验证 |
| --- | --- | --- |
| REPLACE · P1 | `WorkflowOrchestrator._base_task_payload` → `MemoryFirstService.context_state` 与 `ScopedContextService.select`，以及旧上下文构造 | 两套选择条件能力不等价。现有工作流仍使用字面名召回。先确定性引入角色 ID、剧情点、章号和揭露边界。对照上下文预览与正式发送内容并测试历史数据，完成迁移后移除已被覆盖的旧选择分支 |
| SIMPLIFY / MERGE · P1 | `workflow_routes._workflow_context`、`partial_approval_routes.page`、纠错页面各自判断下一步 | 恢复、单章重试和继续整批的副作用不同。提取统一只读动作计算，分段与整批写入继续由各自业务校验。旧链接对照无遗漏后移除重复展示 |
| KEEP → REPLACE · P1 | `generation_version` 下的正文、摘要及审核协议 | 测试数据库两代各有未结束工作流。旧快照承载恢复位置与 schema。只有旧工作流都结束或用副本证明安全迁移，才退役旧调度入口。可读历史仍按原格式保留 |
| MERGE · P2 | `agents/prompts.py`、`summary_policy.py`、`writing_requirements.py`、`correction_policy.py` 与编排/按需组装 | 存在相似附加指令，阶段约束和已有快照存在差异。先捕获最终请求，移除经验证的重叠指令。保持格式、审批和证据约束。没有已验证职责完全相同的 Agent 可删除 |
| KEEP · P2 | `providers/`、`services/provider_resolution.py`、`services/output_capacity.py`、`context/budget.py` | 支持不同供应商协议、模型能力和凭证；单次输出、输入预算和累计成本三者不等价。先比较实际调用和异常副作用，留住已有兼容配置 |
| KEEP · P2 | `services/author_revisions.py`、`services/author_edits.py`、审阅和批次路由 | 同为作者改稿入口，但整批重写、局部原子采用和分段批准语义不同。先在作者工作台归一入口，再评估是否能替代后端路径 |
| KEEP · P2 | `alembic/versions`、ORM 注册、版本化 Prompt 和审计记录 | 有真实数据库升级、旧数据读取或复盘依赖。验证迁移、回滚、数据一致性后再处理临时兼容；已发布迁移的历史不能当备份重复代码移除 |
| KEEP · P3 | `scripts/test_llm_connection.py`、`scripts/preview_scoped_context.py`、`tests/_manual_plot_abc.py`、7 个静态文件 | 有文档、测试或 Jinja 调用。手动诊断脚本不应因不在默认测试发现范围被删除 |
| KEEP · P3 | 10 个运行依赖、4 个测试依赖 | 依赖涵盖网络协议、表单、会话、模板、ORM、迁移、配置、服务启动及测试工具。CLI、pytest 插件和打包依赖不能以无 import 判定。仓内未见对应依赖锁。此次没有经证实可退役的依赖 |

已删除 1 个未接入的接口定义、收敛 2 份重复表。没有删除 Prompt、Agent、功能路由、静态资源或用户数据。全项目任意粒度的重复率、全量死代码数和第三方调度可见性仍需专门度量。相关统计及当前失败清单见 [验证报告](evaluation-report.md)。

## 以后每批的检查

先定位现有实现和真实消费者，再分类为删除、合并、简化、替换或保留。涉及迁移的路径记录退出条件与回滚方式。每批使用固定用例核对请求、写入和状态流转，检查动态加载和历史版本，再暂存本批差异。优先清除已验证的替代路径，诊断与历史数据继续遵循独立生命周期。
