"""Evidence matching and allowlisted diagnostics; never infer story facts."""
import re


EVIDENCE_LABELS = {
    'name_relation_unproven': '称呼与人物的关系没有明确正文依据，暂不采用该映射。',
    'quote_not_found': '引文未在正文中找到；请复制支持该变化的连续原文。',
    'quote_ambiguous': '格式对齐后引文有多处匹配；请补充上下文以唯一定位。',
    'subject_not_in_quote': '人物引文未包含该人物名称；请选取包含姓名和变化事实的连续原文。',
    'entity_module': '非人物分类不能填写人物标识。',
    'entity_mismatch': '人物标识与本项目人物姓名不匹配；请核对角色卡。',
    'entity_ambiguous': '存在同名人物；请明确选择所属角色卡。',
    'body_unavailable': '当前正文版本不可用或已变化；请刷新并核对正文。',
    'policy_disabled': '尚未启用增量记忆；请核对工作流设置。',
    'patch_invalid': '记忆结果未通过校验；请核对字段与当前正文。',
}


def safe_issue(value):
    value = value if isinstance(value, dict) else {}
    code = value.get('code')
    index = value.get('index')
    return {'code': code if isinstance(code, str) and code in EVIDENCE_LABELS else 'patch_invalid',
            'index': index if type(index) is int and 0 <= index < 24 else None}


def issue_detail(value):
    issue = safe_issue(value)
    prefix = f"第 {issue['index'] + 1} 条记忆：" if issue['index'] is not None else ''
    return prefix + EVIDENCE_LABELS[issue['code']]


class MemoryEvidenceError(ValueError):
    def __init__(self, code='patch_invalid', index=None):
        issue = safe_issue({'code': code, 'index': index})
        self.code, self.index = issue['code'], issue['index']
        super().__init__(self.code)

    @property
    def issue(self):
        return {'code': self.code, 'index': self.index}


def _spaced(text):
    """Collapse whitespace runs, retaining offsets into the unchanged source."""
    chars, spans = [], []
    for match in re.finditer(r'\s+|\S', text):
        chars.append(' ' if match[0].isspace() else match[0])
        spans.append(match.span())
    return ''.join(chars), spans


def match_quote(body, quote):
    start = body.find(quote)
    if start >= 0:
        return start, quote
    normalized, spans = _spaced(body)
    target = _spaced(quote)[0].strip()
    start = normalized.find(target) if target else -1
    # A model may close an excerpt taken from the middle of a longer dialogue.
    # Remove only that final delimiter, never sentence punctuation or interior text.
    quote_pairs = {'"': '"', '”': '“', '」': '「', '』': '『'}
    if (start < 0 and len(target) >= 8 and target[-1] in quote_pairs
            and target[0] == quote_pairs[target[-1]] and target[-2] in '。！？.!?'):
        target = target[:-1]
        start = normalized.find(target)
    if start < 0:
        # Nested Chinese dialogue may use single rather than double delimiters.
        # Only align those delimiters; retain original offsets, words and punctuation.
        table = str.maketrans({'“':'「','‘':'「','”':'」','’':'」','『':'「','』':'」'})
        normalized = normalized.translate(table)
        target = target.translate(table)
        start = normalized.find(target) if target else -1
        if start < 0:
            raise MemoryEvidenceError('quote_not_found')
    if normalized.find(target, start + 1) >= 0:
        raise MemoryEvidenceError('quote_ambiguous')
    left, right = spans[start][0], spans[start + len(target) - 1][1]
    original = body[left:right]
    if len(original) > 240:
        raise MemoryEvidenceError('quote_not_found')
    return left, original
