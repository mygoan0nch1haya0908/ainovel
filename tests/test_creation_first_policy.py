import pytest
from ainovel.agents.creation_first import MemoryCandidate, select_memory, needs_author, Conflict


def candidate(**kw):
    data=dict(category='CHARACTERS',subject='林舟',field='location',fact='留在港口调查',quote='林舟留在港口调查。',
              importance='medium',future_relevance=True,confidence=0.9,tier='B',active=True)
    return MemoryCandidate(**(data|kw))


def test_temporary_and_system_metadata_are_not_memory():
    body='林舟留在港口调查。审核通过。'
    selected,decisions=select_memory([candidate(tier='C'),candidate(fact='审核通过',quote='审核通过。')],body,[])
    assert selected.changes==[] and all(d['action']=='IGNORE' for d in decisions)


def test_reuse_key_and_keep_story_investigation():
    old=[dict(module='CHARACTERS',subject='林舟',field='location',value='船上',entity_id=None,active=True)]
    result,decisions=select_memory([candidate()], '林舟留在港口调查。',old)
    assert result.changes[0].value=='留在港口调查' and decisions[0]['action']=='UPDATE'


def test_only_dependent_high_impact_conflict_blocks():
    assert not needs_author(Conflict(level=1,message='拼写错误',depends_on_next=True))
    assert not needs_author(Conflict(level=3,message='可能是伏笔',depends_on_next=False,possible_intentional=True))
    assert needs_author(Conflict(level=4,message='角色同时在两个地点',depends_on_next=True))


def test_unproven_candidate_does_not_interrupt_whole_chapter():
    selected,decisions=select_memory([candidate(quote='编造证据')],'林舟留在港口调查。',[])
    assert not selected.changes and decisions[0]['reason']=='evidence_unavailable'
