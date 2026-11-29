"""Creation-first wire contracts and deterministic memory admission."""
from typing import Literal
from pydantic import Field
from ainovel.agents.contracts import AgentSchema, WorkChapterDraft, ChapterCoverage
from ainovel.agents.memory_first import MODULES, MemoryChange, MemoryPatch
from ainovel.agents.memory_evidence import match_quote


class MemoryCandidate(AgentSchema):
    category: MODULES
    subject: str = Field(min_length=1,max_length=60)
    field: str = Field(min_length=1,max_length=40)
    fact: str = Field(min_length=1,max_length=160)
    quote: str = Field(min_length=1,max_length=240)
    importance: Literal['low','medium','high']
    future_relevance: bool = Field(strict=True)
    confidence: float = Field(ge=0,le=1)
    tier: Literal['A','B','C'] = 'C'
    active: bool = True
    entity_id: str | None = None


class CreativeDraft(WorkChapterDraft):
    memory_candidates: list[MemoryCandidate] = Field(max_length=24)


class Conflict(AgentSchema):
    level: int = Field(ge=0,le=4,strict=True)
    message: str = Field(max_length=220)
    depends_on_next: bool = False
    possible_intentional: bool = False
    subjects: list[str] = Field(default_factory=list,max_length=8)


class SimpleFix(AgentSchema):
    old: str = Field(min_length=1,max_length=120)
    new: str = Field(min_length=1,max_length=120)
    source_key: str = Field(min_length=1,max_length=255)
    quote: str = Field(min_length=1,max_length=240)
    possible_intentional: bool = False


class LightReview(ChapterCoverage):
    conflicts: list[Conflict] = Field(default_factory=list,max_length=12)
    auto_fixes: list[SimpleFix] = Field(default_factory=list,max_length=12)


def needs_author(conflict):
    return conflict.level>=4 and conflict.depends_on_next


SYSTEM_RESULTS={'审核通过','证据校验通过','章节生成成功','一致性检测成功','Memory 更新完成','系统处理完成','测试通过'}


def select_memory(candidates,body,existing,*,name_resolver=None):
    known={(r['module'],r.get('entity_id') or r['subject'],r['field']):r for r in existing}
    selected={};decisions=[]
    for item in candidates:
        reason=None
        if item.fact.rstrip('。.!！') in SYSTEM_RESULTS: reason='system_metadata'
        elif not item.future_relevance or item.importance=='low': reason='no_future_value'
        elif item.category in {'CHARACTERS','LOCATIONS','ITEMS'} and item.tier=='C': reason='temporary_entity'
        elif item.confidence<0.7: reason='uncertain_fact'
        try:
            _,quote=match_quote(body,item.quote)
            if item.category=='CHARACTERS' and item.subject not in quote and not (name_resolver and name_resolver(item.subject,quote)):
                raise ValueError('unbound character')
            change=MemoryChange(module=item.category,subject=item.subject,field=item.field,value=item.fact,
                quote=quote,active=item.active,entity_id=item.entity_id)
        except ValueError: reason=reason or 'evidence_unavailable'
        if reason:
            decisions.append({'subject':item.subject,'field':item.field,'action':'IGNORE','reason':reason});continue
        key=(change.module,change.entity_id or change.subject,change.field)
        old=selected.get(key) or known.get(key)
        old_value=old.value if isinstance(old,MemoryChange) else old.get('value') if old else None
        old_active=old.active if isinstance(old,MemoryChange) else old.get('active') if old else None
        if old_value==change.value and old_active==change.active:
            decisions.append({'subject':item.subject,'field':item.field,'action':'IGNORE','reason':'unchanged'});continue
        action='MERGE' if key in selected else ('UPDATE' if key in known else 'SAVE')
        selected[key]=change
        decisions.append({'subject':item.subject,'field':item.field,'action':action})
    return MemoryPatch(changes=list(selected.values())),decisions


WRITER_INSTRUCTION='''同时返回 memory_candidates；只提交未来影响人物行为、主线、关系、伏笔、规则或关键物品的候选事实。不要罗列每个动作或调查节点。每项包含 category、subject、field、fact、quote、importance、future_relevance、confidence、tier、active、entity_id（未知为null）。普通临时人物/过场地点/一次性物品用tier C，核心角色A、重要配角B。事实原文证据必须连续精确，人物引文须含姓名。同一剧情线用稳定subject和current_state字段提交完整的当前状态，沿用已有实体字段，保留未解决伏笔；不要每次创建新键。无变化则空列表。审核成功等系统状态不是故事记忆。候选仍需批次审批。正文长度和内容完整性优先，不压缩小说正文。'''
REVIEW_INSTRUCTION='''仅作轻量显著矛盾检查，返回LightReview。保留goal、ending_hook的简短原文依据；conflicts和auto_fixes没有内容时为空。只检查重要人物姓名/身份/生死/地点/关系/阵营、关键物品、明确时间顺序与世界硬规则，不复述剧情或描述普通环境差异。LEVEL0无问题；1明确笔误；2正常状态变化；3潜在剧情影响；4核心冲突。depends_on_next仅在下一段必须依赖答案时为true。记忆污染、伪装、欺骗、不可靠叙述或伏笔可能时标记possible_intentional，不自动改核心内容。auto_fixes只提出有canonical_fixes中唯一正式依据的局部名称/简称笔误，source_key必须来自该输入，quote为含old的一处连续原文，new为该正式记录的值。禁止靠相似名称猜身份，禁止全章重写。只返回必要字段，不输出推理过程或审核报告。'''

WRITER_INSTRUCTION+='''人物首次出场须自然交代身份、来意或与当前剧情的联系，避免无引入地出现新角色或新剧情。先检查输入中的人物及时间状态：合理的新角色是剧情发展，不是矛盾，应创建 CHARACTERS 候选记忆；不要凭相似称呼合并旧人物。全名作为稳定 subject；简称、昵称和别名用现有 memory_candidates 中 field=short_name、nickname、alias 分别记录，fact 只写对应称呼，quote 引用明确介绍这两个称呼关系的连续正文，例如“林舟，人称夜猫”。不要为备案添加新的顶层 JSON 字段。后续状态沿用全名并使用已登记称呼；这些候选在本批批准后才进入正式人物记忆。'''
REVIEW_INSTRUCTION+='''普通新角色、合理的新剧情、已备案简称或昵称不是错误，不要求作者逐项确认。新角色若缺引入，应指出具体欠缺，不将其误判为既有人物；只有有证据的严重前后矛盾才标为level 4并请求作者决定。'''
REVIEW_INSTRUCTION+='''goal.excerpt和ending_hook.excerpt各选一段足以支持判断的简短连续原文，逐字引用，不用省略号拼接，不改标点，不以剧情概述代替引文。'''
