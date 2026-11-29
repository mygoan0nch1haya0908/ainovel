"""Evidence-bound names shared by drafting, memory admission and registration."""
from hashlib import sha256
import re
from sqlalchemy import select, or_,func
from ainovel.models import CharacterEntity, CharacterObservationRecord, WorkflowArtifact, GenerationWorkflow, WorkflowStep,StoryMemoryEntry

NAME_FIELDS={'alias','short_name','nickname','别名','简称','昵称'}


def explicit_name(subject,alias,evidence):
    return len(alias)>=2 and bool(re.search(r'(?<![\w·])'+re.escape(subject)+
        r'(?:[，,\s]*|的)(?:别名|昵称|绰号|外号|人称|简称|又名|叫作)(?:是|为|叫)?[\s:：“‘「『\"\']*'+
        re.escape(alias)+r'(?=$|[\s，。；！？,.;!?：:“”‘’「」『』\"\'])',evidence))


def short_name(known_names,subject,quote):
    """A unique full dotted name may use a component; never fuzzy-match a nickname."""
    if subject not in known_names or '·' not in subject:return None
    for part in subject.split('·'):
        if len(part)<2 or part not in quote:continue
        if any(name!=subject and part in name and name in quote for name in known_names):continue
        if re.search(r'[A-Za-z]',part) and not re.search(r'(?<![A-Za-z])'+re.escape(part)+r'(?![A-Za-z])',quote):continue
        owners={name for name in known_names if name==part or part in name.split('·')}
        if owners=={subject}:return part
    return None


def resolve_name(session,workflow_id,ordinal,subject,quote,*,patch=()):
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.agents.memory_evidence import match_quote
    w=session.get(GenerationWorkflow,workflow_id)
    body=MemoryFirstService(session).body(workflow_id,ordinal)
    parts=[p for p in subject.split('·') if len(p)>=2]
    # Query only potentially matching identities, never the full character library.
    names=set(session.scalars(select(CharacterEntity.name).where(CharacterEntity.project_id==w.project_id,
        or_(*[CharacterEntity.name.contains(p,autoescape=True) for p in parts]))))
    rows=session.scalars(select(CharacterObservationRecord).where(
        CharacterObservationRecord.workflow_id==workflow_id,CharacterObservationRecord.ordinal<=ordinal,
        CharacterObservationRecord.status.in_(('CANDIDATE','OFFICIAL')),
        or_(*[CharacterObservationRecord.name.contains(p,autoescape=True) for p in parts])))
    for row in rows:
        source=session.get(WorkflowArtifact,row.body_id);summary=session.get(WorkflowArtifact,row.summary_id)
        if not source or not summary:continue
        steps=[session.get(WorkflowStep,a.step_id) for a in (source,summary)]
        if (all(st.status=='COMPLETED' and st.active_artifact_id==a.id for st,a in zip(steps,(source,summary)))
                and sha256(source.text_content.encode()).hexdigest()==row.body_hash
                and any(row.name in ref.get('quote','') and ref['quote'] in source.text_content for ref in row.evidence)):
            names.add(row.name)
    if subject in body.text_content:names.add(subject)
    names.update(name for name in re.findall(r'[\u3400-\u9fff]{2,6}·[\u3400-\u9fff]{2,8}',body.text_content)
        if not name.startswith(subject))
    result=short_name(names,subject,quote)
    if result:return result
    # New nickname records must introduce both names explicitly in the chapter.
    aliases=[]
    for change in patch:
        if change.module!='CHARACTERS' or change.field not in NAME_FIELDS:continue
        try:_,evidence=match_quote(body.text_content,change.quote)
        except ValueError:continue
        if explicit_name(change.subject,change.value,evidence):
            aliases.append((change.subject,change.value))
    # Previously accepted names are retrieved by canonical subject, source checked.
    memory=MemoryFirstService(session)
    official,pending=memory.context_state(w,ordinal,subject)
    aliases.extend((v['subject'],v['value']) for v in official+pending
        if v['module']=='CHARACTERS' and v['field'] in NAME_FIELDS and v.get('active',True))
    for owner,alias in aliases:
        if owner!=subject or len(alias)<2 or alias not in quote:continue
        owners={name for name,value in aliases if value==alias}
        other=session.scalar(select(CharacterEntity.id).where(CharacterEntity.project_id==w.project_id,
            CharacterEntity.name==alias,CharacterEntity.name!=subject).limit(1))
        other_alias=session.scalar(select(StoryMemoryEntry.id).where(StoryMemoryEntry.project_id==w.project_id,
            StoryMemoryEntry.state_scope=='official',StoryMemoryEntry.source_key.like('mf:%'),
            func.json_extract(StoryMemoryEntry.text,'$.field').in_(tuple(NAME_FIELDS)),
            func.json_extract(StoryMemoryEntry.text,'$.value')==alias,
            func.json_extract(StoryMemoryEntry.text,'$.subject')!=subject).limit(1))
        if owners=={subject} and not other and not other_alias:return alias
    return None
