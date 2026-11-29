"""Fixed local validation reasons; never put model text in diagnostics."""
MESSAGES = {
    'memory_reference_source': '引用的来源 ID 不属于当前分块。',
    'memory_reference_range': '引用字符范围超出当前分块。',
    'memory_entry_identity': '试图修改未提供的记忆条目 ID。',
    'memory_point_unknown': '关联的剧情点 ID 不在当前批准规划中。',
    'memory_scope_missing': '局部记忆缺少剧情点、实体或结束章号等适用范围。',
    'memory_entry_schema': '记忆条目的分类、字段类型或章节范围不符合约定。',
    'memory_internal_error': '本地处理出现未预期异常；已保留可用响应证据，请检查代码。',
}


class MemoryValidationError(ValueError):
    def __init__(self, code, index=None):
        self.code = code if code in MESSAGES else 'memory_internal_error'
        self.index = index if type(index) is int and index >= 0 else None
        super().__init__(MESSAGES[self.code])
