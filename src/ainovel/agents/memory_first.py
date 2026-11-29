"""Bounded state changes; a human digest is derived locally, never retold by an LLM."""
from typing import Literal
from pydantic import Field, field_validator, model_validator
from ainovel.agents.contracts import AgentSchema, ChapterSummaryDelta
from ainovel.agents.correction_contracts import CharacterObservation
from ainovel.context import ConservativeEstimator

DIGEST_LIMIT = 1000
MODULES = Literal['GLOBAL_STATE','CHARACTERS','RELATIONSHIPS','FACTIONS','WORLD_RULES',
                  'LOCATIONS','ITEMS','PLOT_THREADS','FORESHADOWING','RESOLVED_THREADS','RECENT_EVENTS']


class MemoryChange(AgentSchema):
    module: MODULES
    subject: str = Field(min_length=1, max_length=60)
    field: str = Field(
        min_length=1, max_length=40,
        pattern=r'^[A-Za-z\u3400-\u9FFF][A-Za-z0-9_\u3400-\u9FFF]*$',
        description='Memory field label, not a path. Reuse the exact existing key; new keys may use Chinese or ASCII letters, digits and underscores.',
    )
    value: str = Field(min_length=1, max_length=160)
    quote: str = Field(min_length=1, max_length=240)
    active: bool = Field(strict=True, description='False for resolved or currently irrelevant states; retain in archive.')
    entity_id: str | None = Field(default=None, max_length=36, description='Existing character ID only when explicitly known; required for ambiguous names.')

    @field_validator('subject','value','quote')
    @classmethod
    def not_blank(cls,value):
        if not value.strip(): raise ValueError('memory fields must be nonblank')
        return value


class MemoryPatch(AgentSchema):
    changes: list[MemoryChange] = Field(max_length=24)

    @model_validator(mode='after')
    def unique_fields(self):
        keys=[(v.module,v.entity_id or v.subject,v.field) for v in self.changes]
        if len(keys)!=len(set(keys)): raise ValueError('duplicate memory field')
        return self


class StoredMemory(ChapterSummaryDelta):
    character_observations: list[CharacterObservation] = Field(default_factory=list)

    @field_validator('summary')
    @classmethod
    def summary_is_nonblank(cls,value):
        if ConservativeEstimator().estimate(value)>DIGEST_LIMIT:
            raise ValueError('chapter digest exceeds 1000 estimated tokens')
        return value  # Empty means the author disabled the optional human digest.

    @model_validator(mode='after')
    def valid_patch(self):
        if set(self.state_delta)!={'_memory_version','changes'} or self.state_delta['_memory_version']!=1:
            raise ValueError('invalid versioned memory patch')
        MemoryPatch.model_validate({'changes':self.state_delta['changes']})
        return self


def is_memory_patch(value):
    return isinstance(value,dict) and value.get('_memory_version')==1


def short_digest(value):
    """Bound old digests only in temporary input; never rewrite approved artifacts."""
    while ConservativeEstimator().estimate(value)>600:
        value=value[:max(0,len(value)-100)]
    return value


def render_digest(patch: MemoryPatch, enabled=True):
    if not enabled: return ''
    groups={title:[] for title in ('核心事件','人物变化','新增信息','伏笔','章节结束状态')}
    for change in patch.changes:
        title=('核心事件' if change.module=='RECENT_EVENTS' else
               '人物变化' if change.module in {'CHARACTERS','RELATIONSHIPS'} else
               '伏笔' if change.module in {'FORESHADOWING','PLOT_THREADS','RESOLVED_THREADS'} else
               '新增信息' if change.module in {'WORLD_RULES','FACTIONS'} else '章节结束状态')
        if len(groups[title])<5:
            groups[title].append(f'- {change.subject}：{change.value}'+('（已结束／归档）' if not change.active else ''))
    # Headings are always present; omission affects only the human digest, not state.
    def text(): return '\n'.join(title+'：\n'+('\n'.join(lines) if lines else '- 无新增记录') for title,lines in groups.items())
    while ConservativeEstimator().estimate(text())>600:
        longest=max(groups,key=lambda key:sum(len(v) for v in groups[key]))
        if not groups[longest]: break
        groups[longest].pop()
    return text()


MEMORY_PROMPT = '''仅提取本章相对 active_memory 与 candidate_state 真正改变的事实，返回 MemoryPatch JSON。candidate_state 是本批前序章节的最新候选状态，active=false 表示已结束，不能重复激活。不要总结或复述剧情，不输出分析、正文、摘要或未请求字段。
顶层只含 changes 数组；每项必填 module、subject、field、value、quote、active。active 必须是 JSON 布尔值 true 或 false，不能省略或写成字符串。entity_id 仅填写输入中明确提供的既有人物ID，否则省略或为 null；不添加其他字段。
分类：人物/关系/世界/已确认设定/已揭露信息/伏笔新增推进回收/未解决冲突/物品/位置/未来必须保持一致的事件。
每项只更新一个当前字段，沿用已有 module、subject、field；未变化的字段不输出，不重建完整人物档案。
field 是字段名称，不是路径；必须原样复用已有键，不翻译、不另起同义键。新字段以英文字母或汉字开头，只用汉字、英文字母、数字和下划线，最多40字符。
value 只写结果、代价及未来影响；quote 为证明该变化的连续原文，必须逐字复制正文，不得改写、拼接或省略中间文字。截取对话中途时，不要为引文补齐结束引号，JSON转义与原文字符需区分。CHARACTERS 的每条 quote 必须同时包含 subject 的人物姓名和变化事实，不能仅引用“他/她”；没有含姓名的证据时不要猜归属。无法在240字符内引用时提取更小的事实，不能伪造引文。人物 subject 使用正文明确出现的名称，不能猜身份或合并同名人物。
回收伏笔时沿用原 module、subject、field 并设置 active=false；不能另建一个新键让旧伏笔仍处于活动状态。无变化时 changes=[]。
以下仅演示格式，不是本章事实，不得照搬。格式示例：{"changes":[{"module":"CHARACTERS","subject":"示例人物","field":"status","value":"离开城门","quote":"示例人物离开城门。","active":true}]}
保持必要事实和JSON完整，不为凑满容量扩写；不填写来源ID、哈希或字符位置，这些由程序绑定。候选事实仍需作者批准。'''
