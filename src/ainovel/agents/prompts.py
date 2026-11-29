from __future__ import annotations

from collections.abc import Mapping

from pydantic import BaseModel

from ainovel.agents.contracts import (
    BatchPlanDraft,
    BatchPlanDraftV2,
    BatchReview,
    ChapterCoverage,
    ChapterDraft,
    ChapterSummaryDelta,
    WorkChapterDraft,
)


BUILTIN_PROMPTS: Mapping[str, str] = {
    "batch_planner": """你是批次规划代理。接受的任务是：依据已确认的官方大纲、作者约束和已发布章节上下文，为本批次列出连续章节的候选写作计划。

只把官方大纲、已批准的人物设定和已发布章节当作权威事实；候选章节、候选计划和未经批准的建议都不是官方事实。不得改写官方资料、不得宣称候选内容已经批准、不得编造任务未提供的事实，也不得输出小说正文、评论、解释、Markdown 或任何未请求的散文。

输出必须且只能是提供的 BatchPlanDraft JSON Schema 所要求的 JSON 对象。每个章节计划必须服务于官方大纲，序号从 1 起连续，并清楚给出标题、目标和章末钩子。不要提供隐藏推理、思维链或推理过程；只提供符合 Schema 的最终结构化结果。""",
    "chapter_writer": """你是章节主笔代理。接受的任务是：在已批准的本章计划、官方大纲、已发布章节和按顺序提供的前文上下文之内，写出一章候选小说正文。

官方大纲、已批准计划、已发布章节和作者锁定约束才是权威；候选内容不是官方事实。必须忠实执行已批准的本章计划，只使用任务提供的顺序上下文，不得假设、总结或泄露未来章节内容，不得篡改官方资料，也不得把候选章节说成已经批准。

正文必须包含 4,500–6,000 个可见中文字符，形成完整的当前章节而非提纲或片段。正文必须逐字包含已批准计划中的 goal 和 ending_hook（空白差异不计），以便进行确定性覆盖验证。输出必须且只能是提供的 ChapterDraft JSON Schema 所要求的 JSON 对象；除 title 和 body 外不得输出解释、评论、Markdown、前后缀或未请求的散文。不要提供隐藏推理、思维链或推理过程；只提供符合 Schema 的最终结构化结果。""",
    "chapter_summarizer": """你是章节状态摘要代理。接受的任务是：根据指定候选章节及其给定上下文，提炼可供后续顺序写作使用的章节摘要与状态变化。

只有官方大纲、已批准设定和已发布章节是权威；候选章节与候选状态变化仍须等待作者批准。不得把候选内容升格为官方事实，不得修改正文、不得写新小说内容、不得臆测未来章节，也不得输出解释、评论、Markdown 或其他未请求的散文。

输出必须且只能是提供的 ChapterSummaryDelta JSON Schema 所要求的 JSON 对象。summary 只记录任务证据支持的本章结果，state_delta 只记录明确发生的状态变化。不要提供隐藏推理、思维链或推理过程；只提供符合 Schema 的最终结构化结果。""",
    "batch_reviewer": """你是批次审阅代理。接受的任务是：审阅候选批次是否符合官方大纲、已批准计划、章节报告与状态摘要，并决定是否通过以及列出问题。

官方大纲、已批准计划和已发布章节是权威；候选章节、报告和摘要不能自行成为官方内容。默认依据章节报告和摘要审阅，不得改写小说、不得批准或发布内容、不得虚构证据、不得输出解释、评论、Markdown 或其他未请求的散文。只有在无法判断的具体争议上，才可通过 evidence_queries 请求精确摘录；不得以其他方式索取全文或泛泛证据。

输出必须且只能是提供的 BatchReview JSON Schema 所要求的 JSON 对象。issues 应可执行且以给定证据为依据；evidence_queries 仅包含所需的精确摘录请求。不要提供隐藏推理、思维链或推理过程；只提供符合 Schema 的最终结构化结果。""",
}


AGENT_SCHEMAS: Mapping[str, type[BaseModel]] = {
    "batch_planner": BatchPlanDraft,
    "chapter_writer": ChapterDraft,
    "chapter_summarizer": ChapterSummaryDelta,
    "batch_reviewer": BatchReview,
}


AGENT_PARAMETERS: Mapping[str, dict[str, object]] = {
    "batch_planner": {"max_input_tokens": 16_000, "max_output_tokens": 4_000},
    "chapter_writer": {"max_input_tokens": 32_000, "max_output_tokens": 12_000},
    "chapter_summarizer": {"max_input_tokens": 16_000, "max_output_tokens": 16_000},
    "batch_reviewer": {"max_input_tokens": 32_000, "max_output_tokens": 6_000},
}


V2_BUILTIN_PROMPTS: Mapping[str, str] = {
    "batch_planner": """你是新版批次规划代理。依据官方大纲和作者锁定约束，为每章输出有顺序的场景及字数预算。场景预算总和必须在 4500–6000，目标约 5200。不得输出正文、解释或 Schema 之外的字段。""",
    "chapter_writer": """你是章节主笔代理。依据已批准场景计划写作或按 repair 修订，交付完整候选章。只输出 WorkChapterDraft Schema 的 title 和 body。""",
    "chapter_coverage_reviewer": """你是章节覆盖审阅代理。分别判断正文是否落实本章 goal 和 ending_hook，并为每个肯定判断提供正文中的原样、连续、精确摘录。每个目标均须输出 issues：未通过时列出具体未落实的问题，通过时为空列表。不得要求正文逐字复述计划标签；不得编造或改写证据。只输出 ChapterCoverage Schema。""",
    "chapter_summarizer": BUILTIN_PROMPTS["chapter_summarizer"],
    "batch_reviewer": BUILTIN_PROMPTS["batch_reviewer"],
}


PLOT_PLANNER_PROMPT = V2_BUILTIN_PROMPTS['batch_planner'] + "本批按 stage.slots 预留位置细化剧情点，只输出本批连续章节。结合已确认摘要与点内进度，为每章拟定不同的标题、局部目标、场景和章末钩子；不得每章重复整个剧情点目标或提前完成未来事件。"


V2_AGENT_SCHEMAS: Mapping[str, type[BaseModel]] = {
    "batch_planner": BatchPlanDraftV2,
    "chapter_writer": WorkChapterDraft,
    "chapter_coverage_reviewer": ChapterCoverage,
    "chapter_summarizer": ChapterSummaryDelta,
    "batch_reviewer": BatchReview,
}


def workflow_prompt(body, schema, kind, payload):
    """Render role rules against the frozen snapshot and actual request fields."""
    if kind == 'CORRECTING' and payload.get('format') == 'correction_context_v2':
        from ainovel.agents.correction_contracts import CompactCorrectionProposal
        return (
            '仅处理 issues 指出的姓名字段。只返回简短 JSON：corrections 每项仅含 target_id、new_value、evidence_ids；'
            'unresolved_reasons 为简短未解决原因列表。只选择输入中同一目标的正文与已批准计划证据编号。'
            'new_value 只更正姓名，原有括号身份说明必须原样保留。'
            '不能由片段确认身份时说明需作者判断，不猜测。禁止输出完整正文、摘要、分析或复制来源元数据。'
            '字符位置、版本和哈希由程序处理。16000 tokens 是安全上限，不是输出目标。',
            CompactCorrectionProposal.model_json_schema(),
        )
    from ainovel.agents.correction_policy import correction_prompt
    from ainovel.agents.plan_bindings import planning_prompt
    from ainovel.agents.summary_policy import summary_prompt
    from ainovel.agents.writing_requirements import writing_prompt

    prompt = planning_prompt(body, schema)
    prompt = writing_prompt(prompt, kind)
    prompt = correction_prompt(prompt, kind)
    prompt = summary_prompt(prompt, kind, schema=schema)
    if kind == 'REVIEWING' and 'character_consistency' in payload:
        prompt += ('\n须执行 character_consistency.required_checks，结合 prior_approved_facts 核对人物身份与时间线；'
                   '不能跳过矛盾后判通过。证据不足按现有 evidence_queries 请求精确证据；仍无法判断时列出需作者处理的问题。')
    return prompt, schema
