"""Relevant canonical facts for the existing review call, never another call."""
import json
from sqlalchemy import select
from ainovel.models import CharacterEntity
from ainovel.services.memory_first import MemoryFirstService, policy
from ainovel.agents.memory_first import is_memory_patch, MemoryPatch


def review_character_context(session,workflow,payload):
    reports=payload.get('chapter_reports',[])
    query=json.dumps(reports,ensure_ascii=False)
    memory=MemoryFirstService(session)
    first=min((r['ordinal'] for r in reports),default=1)
    facts=memory.active(workflow.project_id,query,before=memory.chapter_number(workflow,first)) if policy(session,workflow.id) else []
    names=set()
    for report in reports:
        delta=report.get('state_delta',{})
        if is_memory_patch(delta):
            patch=MemoryPatch.model_validate({'changes':delta['changes']})
            names.update(c.subject for c in patch.changes if c.module=='CHARACTERS')
    entities=session.scalars(select(CharacterEntity).where(CharacterEntity.project_id==workflow.project_id,
        CharacterEntity.name.in_(names)).order_by(CharacterEntity.name,CharacterEntity.id)).all() if names else []
    return {'existing_characters':[{'name':e.name,'entity_id':e.id} for e in entities],
        'prior_approved_facts':facts,
        'required_checks':['核对新增人物与已有姓名、身份是否冲突；简称或同名不能凭猜测合并。',
            '对照已批准事实与本批变化，检查出场时间、死亡/存活、年龄与事件先后是否矛盾。',
            '缺少判断所需证据时请求具体摘录；不能把没有发现重复姓名当成时间线通过。']}
