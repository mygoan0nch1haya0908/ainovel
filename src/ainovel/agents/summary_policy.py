"""Shared summary guidance for legacy and scoped requests; no extra model calls."""

SUMMARY_OUTPUT_TOKENS = 16000

COMPACT_SUMMARY_INSTRUCTIONS = (
    '\n只返回约定 JSON，不输出分析过程、Markdown 或正文复述。'
    'summary 简要概括本章关键进展，通常 200–400 汉字；必要时保留关键事实，不为凑长度扩写。'
    'state_delta 只记录本章实际发生的变化，不重复完整世界观、旧章摘要或完整角色档案。'
    '保留未解决伏笔、重要身份限定及后续写作所需状态，不为缩短输出删去关键约束。'
    '短提要仅约束 summary，不限制状态变化和证据所需的输出空间，不为凑满输出容量扩写。'
)

CHARACTER_EVIDENCE_INSTRUCTIONS = (
    '若协议要求 character_observations，同一人物合并一项。identity 必须逐字摘录正文中'
    '“姓名是身份”或“姓名：身份”明确关系中的完整身份，保留限定词，不转述或拼接多个身份。'
    '没有这种明确关系时 identity 留空字符串，不猜测；相关关键事实仍保留在 summary 或 state_delta。'
    '每人选择一至两段能证明身份的最短完整引文，避免重复整段正文。'
    '来源标识与哈希按输入复制，字符位置及引文必须准确；不猜测人物关联。'
)


def summary_prompt(prompt: str, kind: str, *, schema=None) -> str:
    if kind != 'SUMMARIZING':
        return prompt
    prompt += COMPACT_SUMMARY_INSTRUCTIONS
    if schema is None or 'character_observations' in schema.get('properties', {}):
        prompt += CHARACTER_EVIDENCE_INSTRUCTIONS
    return prompt
