"""Shared correction-only request policy, including legacy workflow snapshots."""

CORRECTION_OUTPUT_TOKENS = 16000
CORRECTION_TIMEOUT_SECONDS = 600.0
CORRECTION_LEASE_SECONDS = 720

COMPACT_CORRECTION_INSTRUCTIONS = (
    '\n只返回约定的 JSON，不输出分析过程、Markdown、完整正文、完整摘要或完整计划。'
    '仅处理 issues 明确指出的错误，不扩展为全章改写或完整角色卡生成。'
    '只列出实际变化的叶字段；没有变化的字段不要返回。同一目标路径仅列一次。'
    'path 必须是 JSON Pointer，例如 /state_delta/case_status/employer，'
    '不要写 state_delta.case_status.employer；role 只填写最后一个字段名，例如 employer。'
    '每项仅返回必要的两条证据：正文与对应章节已批准计划各一条，'
    '引文使用足以证明角色身份的最短完整片段，不复制整段或整章。'
    '来源ID和哈希按输入原样复制；无法取得精确证据或位置时，不猜测、不伪造，'
    '将问题用一句话写入 unresolved_reasons。'
    '候选人物不等于已确认身份；不得仅凭同名关联角色实体。'
    '16000 tokens 是安全上限，不是需要填满的目标。'
)


def correction_prompt(prompt: str, kind: str) -> str:
    return prompt + COMPACT_CORRECTION_INSTRUCTIONS if kind == 'CORRECTING' else prompt
