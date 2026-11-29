# 根据作者意见修订

本批计划页提供“按意见修改本批计划”，候选正文页提供“按意见修改候选正文”。原“驳回”仍然只记录原因并结束，不会自动调用模型。

1. 打开修订入口，填写本轮意见；历史驳回原因会准确预填。
2. 正文可选本批1–5章，默认全选；如意见改变计划，勾选“先修改计划”。
3. 保存草稿不调用模型，也不驳回原稿。
4. 核对范围、模型和预算，准备新任务。这一步原子交接项目占用，保留旧内容；失败整体回滚。
5. 明确确认外发及可能费用后，点击生成修订版。
6. 查看差异，并走既有计划或正文审批。新计划批准前不写正文；候选正文不自动发布。

未选章必须能证明与原模型工件相同；v2还需原覆盖检查有效。若被手动修改而无法复用，请将相关章选入修订范围。未选文本原样复制，不制造模型用量；摘要与整批审核重新执行。审核指出承接冲突时暂停，作者决定下一轮范围，不自动扩大。

重复提交令牌不会重复创建/派发任务。中断后用量未知仍保持未知；先核对服务商用量及旧执行是否停止，处理工作流租约/请求占用，再使用“处理上一次中断的提交”。此操作不代表服务商任务已取消，不自动重试。额度、长度、有限修补及输入预算沿用原规则。

已成为正式正文的批次不能修订。来源设定、官方大纲、阶段进度/规划、章节位置、记忆策略变化会阻止继续；需要按当前基线重新规划。历史缺失的证据不补造。

## 数据库与验证

迁移0013仅新增author_revisions/author_revision_runs。上线前停止闲置服务、用SQLite备份API备份数据库，升级后检查foreign_key_check和旧表逐行一致。不得在活动模型请求期间重启。存在修订记录时禁止降级；回退代码前应停止服务并恢复明确备份，不删除原数据库。

本地测试使用现有pytest和FakeProvider，不需要API Key。项目根目录设置PYTHONPATH=src后运行：

```text
python -m pytest tests/test_author_revision_sources.py tests/test_author_revision_start.py tests/test_plan_revision_execution.py tests/test_content_revision_execution.py tests/test_author_revision_web.py tests/test_author_revision_acceptance.py tests/test_author_revision_migration.py
python -m pytest -o addopts='' -q --strict-markers --basetemp=.superpowers/revision-final-tmp
```

真实模型语义质量、服务商实际计费和取消行为不由离线测试证明。独立审查与部署记录见本次实施台账。
