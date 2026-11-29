# 竞品与开源项目对照

调研以公开文档和源码为依据。未运行竞品、未比较生成质量或价格。外部仓库只用于提炼设计，提交不引入第三方源码。

| 对象与证据 | 已查到的调用或交互 | 值得采用 | 代价与局限 |
| --- | --- | --- | --- |
| [Novel Studio AI 上下文源码](https://github.com/YfengJ/novel-studio-ai/blob/main/src/lib/context/contextPack.ts)、[检索源码](https://github.com/YfengJ/novel-studio-ai/blob/main/src/lib/retrieval/hybridRetrieval.ts)、[测试](https://github.com/YfengJ/novel-studio-ai/blob/main/src/lib/context/contextPack.test.ts) | 章纲和场景提供人物与查询，按项目解析姓名或别名，取对应章号的人物状态、最近三个已接纳摘要、上一章尾部，再取时间线和检索结果。测试用五章数据验证最近三份摘要和上章结尾。关键词一路扫描每项目最多 500 个最近块，另一路可使用哈希向量 | 用当前项目的人物 ID、剧情点和章号做强约束。复用已有上下文预览 | 两路命中会分别返回，不能据此断言去重或中文语义质量。低成本采用规则，暂缓移植检索 |
| [novel-studio 输入压缩源码](https://github.com/Xiaoyangy/novel-studio/blob/main/internal/agents/arc_rehearsal_model_input.go)、[测试](https://github.com/Xiaoyangy/novel-studio/blob/main/internal/agents/arc_rehearsal_model_input_test.go)、[RAG 审计](https://github.com/Xiaoyangy/novel-studio/blob/main/docs/design-audits/rag-full-lifecycle-audit-20260905.md) | 剧情弧输入将重复 JSON 值编码成共享引用，测试检查可还原、确定性、小输入不膨胀。技术文档描述从本地索引核验 ID 和哈希，Qdrant 作可重建缓存，审阅和发布绑定正文版本 | 保存可追溯的来源版本和选中原因。写法资料有独立的事实边界。采用同输入对照测量压缩收益 | 回执、索引和压缩协议都有维护成本，压缩可还原也不能证明模型理解。暂缓引入新编码、额外进程与角色模型 |
| [Inkwell 服务源码](https://github.com/joshuaopel/inkwell/blob/main/server.js)、[公开功能与测试说明](https://github.com/joshuaopel/inkwell) | 服务按请求选 provider。规划接口使用独立输出与输入配置，访谈有一次有界修复。公开文档展示选段意见、差异和采用 | 直接在编辑区完成意见到差异的闭环。沿用现有 FakeProvider 捕获请求 | 持续「故事至今」提要有独立维护路径。借鉴操作和验证方法，不采用不断增长的总摘要 |
| [Novelcrafter Codex](https://www.novelcrafter.com/help/docs/codex/anatomy-codex-entry)、[Aliases & Mentions](https://www.novelcrafter.com/help/docs/codex/aliases--mentions) | 官方文档提供角色等类型、别名、提及与按剧情进展变化的条目 | 作品资料的入口应让作者看见适用范围和实体名。适合沿用现有人物实体与章节范围 | 专有产品内部算法、模型调用数和成本不可从交互说明推出。采用界面概念，避免新增一套资料存储 |
| [Sudowrite Story Bible](https://docs.sudowrite.com/using-sudowrite/1ow1qkGqof9rtcyGnrWUBS/what-is-story-bible/jmWepHcQdJetNrE991fjJC)、[Scenes & Draft](https://docs.sudowrite.com/using-sudowrite/1ow1qkGqof9rtcyGnrWUBS/scenes--chapter-prose/49p5MTVxTKkVFEC5rVUzpY) | 官方文档说明从大纲到场景再到正文，作者可补充章节指令。场景和正文生成参考明确提及的人物和世界设定 | 把场景目标、所需人物和作者意见放在正文附近。正文引擎以确认过的计划为输入 | 未验证后台检索、重试策略和真实费用。长篇项目仍需要可靠的远期伏笔和状态查询 |

本轮应用的结论是减少内部重复入口、保留既有流程边界和来源语义。未来 RAG 的优先序为角色和剧情点过滤、中文关键词候选、离线评估，最后才考虑语义向量。
