"""Bounded validation metadata only: never retain input values or validator messages."""

SCHEMA_ERROR_LABELS = {
    'missing': '缺少必填字段', 'extra_forbidden': '出现约定之外的字段',
    'int_type': '必须是整数', 'int_parsing': '不能解析为整数',
    'bool_type': '必须是布尔值',
    'string_type': '必须是文本', 'list_type': '必须是列表', 'dict_type': '必须是对象',
    'model_type': '必须是对象', 'literal_error': '固定格式标记不正确',
    'greater_than_equal': '低于允许的最小值', 'less_than_equal': '超过允许的最大值',
    'too_short': '列表长度不足', 'too_long': '列表长度过长',
    'string_too_short': '文本过短', 'string_too_long': '文本过长',
    'string_pattern_mismatch': '标识格式不正确',
    'value_error': '结构约束未通过（例如顺序、依赖或总章数）',
    'validation_error': '未通过结构校验',
    'summary_blank': '摘要不能为空或只有空白',
    'state_delta_json_invalid': '状态变化文本不是合法 JSON',
    'state_delta_object_required': '状态变化必须为 JSON 对象（不能是数组或 null）',
    'correction_path_invalid': '纠错目标必须是 /summary 或 /state_delta/ 下的叶字段 JSON Pointer；点分隔写法须唯一匹配原摘要',
    'evidence_interval_invalid': '证据引文与起止位置不一致：end - start 必须等于引文字符数',
    'correction_unchanged': '修正前后值相同，没有实际修改',
}

JSON_TYPES = {'string', 'object', 'array', 'null', 'boolean', 'number', 'missing'}


def diagnostic_schema(schema_name):
    from ainovel.agents.contracts import ChapterSummaryDelta, PlotPointBatchPlanDraft, ChapterDraft
    from ainovel.agents.correction_contracts import CorrectionProposal, CompactCorrectionProposal, ChapterSummaryWithCharacters, CharacterExtraction
    from ainovel.agents.memory_first import MemoryPatch, StoredMemory
    known = {model.__name__: model for model in (
        ChapterSummaryDelta, CorrectionProposal, CompactCorrectionProposal, ChapterSummaryWithCharacters, CharacterExtraction,
        MemoryPatch, StoredMemory)}
    if isinstance(schema_name, str) and schema_name in known:
        return known[schema_name].model_json_schema()
    return {'schemas': [PlotPointBatchPlanDraft.model_json_schema(), ChapterDraft.model_json_schema()]}


def json_type(value):
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, dict):
        return 'object'
    if isinstance(value, list):
        return 'array'
    return 'number'


def safe_schema_issues(issues, schema):
    fields = {'unknown_field'}
    def visit(value):
        if isinstance(value, dict):
            fields.update(value.get('properties', {}))
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(schema)
    result = []
    if not isinstance(issues, (list, tuple)):
        return result
    for issue in issues[:8]:
        if not isinstance(issue, dict):
            continue
        location = issue.get('loc', [])
        if not isinstance(location, (list, tuple)):
            location = []
        loc = [part if type(part) is int and 0 <= part <= 500
               else part if isinstance(part, str) and part in fields else 'unknown_field'
               for part in location[:6]]
        code = issue.get('type')
        safe = {'loc': loc, 'type': code if isinstance(code, str) and code in SCHEMA_ERROR_LABELS else 'validation_error'}
        for key in ('expected_type', 'actual_type'):
            value = issue.get(key)
            if isinstance(value, str) and value in JSON_TYPES:
                safe[key] = value
        result.append(safe)
    return result
