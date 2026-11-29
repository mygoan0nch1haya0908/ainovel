from hashlib import sha256
from uuid import uuid4
import pytest
from test_orchestrator import ready_project,session_factory,clock
from test_partial_approval_service import two_ready,second_draft
from test_memory_evidence_recovery import item
from ainovel.services.character_names import short_name
from ainovel.services.memory_first import MemoryFirstService,MemoryEvidenceError
from ainovel.models import CharacterEntity,StoryMemoryEntry


def text_body(session,w,text):
    body=second_draft(session,w)
    body.text_content=text;body.payload={**body.payload,'body':text}
    body.content_hash=sha256(text.encode()).hexdigest()
    session.commit()
    return body


def test_unique_short_name_does_not_merge_namesakes_or_guess_nicknames():
    assert short_name({'埃德蒙·维恩'},'埃德蒙·维恩','埃德蒙打开门。')=='埃德蒙'
    assert short_name({'埃德蒙·维恩','埃德蒙·李'},'埃德蒙·维恩','埃德蒙打开门。') is None
    assert short_name({'埃德蒙·维恩','埃德蒙'},'埃德蒙·维恩','埃德蒙打开门。') is None
    assert short_name({'埃德蒙·维恩'},'埃德蒙·维恩','夜猫打开门。') is None
    assert short_name({'安娜·史密斯','安娜贝尔'},'安娜·史密斯','安娜贝尔打开门。') is None
    assert short_name({'Anna·Smith','Annabelle'},'Anna·Smith','Annabelle opened the gate.') is None


def test_new_character_nickname_is_recorded_with_introduction_without_new_call(session,two_ready):
    w=two_ready;m=MemoryFirstService(session);m.enable(w.id,w.revision,'author')
    from ainovel.services.character_memory import CharacterMemoryService
    CharacterMemoryService(session).install_snapshot(w.id)
    text_body(session,w,'林舟，人称夜猫，是受雇来引路的向导。夜猫在城门等待。')
    patch={'changes':[item(module='CHARACTERS',subject='林舟',field='nickname',value='夜猫',
        quote='林舟，人称夜猫，是受雇来引路的向导。'),
        item(module='CHARACTERS',subject='林舟',field='status',value='在城门等待',quote='夜猫在城门等待。')]}
    result=m.materialize(w.id,2,patch)
    assert result.state_delta['changes'][1]['subject']=='林舟'
    assert result.character_observations[0].name=='林舟'
    assert not session.query(StoryMemoryEntry).count()
    # Another canonical character owns this name: do not silently merge.
    session.add(CharacterEntity(id=str(uuid4()),project_id=w.project_id,name='夜猫'))
    session.commit()
    with pytest.raises(MemoryEvidenceError):m.materialize(w.id,2,patch)


def test_unique_full_name_short_form_is_registered_locally(session,two_ready):
    w=two_ready;m=MemoryFirstService(session);m.enable(w.id,w.revision,'author')
    text_body(session,w,'埃德蒙·维恩走进城门。埃德蒙接下委托。')
    result=m.materialize(w.id,2,{'changes':[item(module='CHARACTERS',subject='埃德蒙·维恩',
        value='接下委托',quote='埃德蒙接下委托。')]})
    assert any(c['field']=='short_name' and c['value']=='埃德蒙' for c in result.state_delta['changes'])


@pytest.mark.parametrize('introduction',['林舟看着夜猫离开。','林舟说：小梅的昵称是夜猫。','小林舟的昵称是夜猫。'])
def test_cooccurrence_does_not_invent_nickname_relationship(session,two_ready,introduction):
    w=two_ready;m=MemoryFirstService(session);m.enable(w.id,w.revision,'author')
    text_body(session,w,introduction+'夜猫在城门等待。')
    with pytest.raises(MemoryEvidenceError):m.materialize(w.id,2,{'changes':[
        item(module='CHARACTERS',subject='林舟',field='nickname',value='夜猫',quote=introduction),
        item(module='CHARACTERS',subject='林舟',field='status',value='在城门等待',quote='夜猫在城门等待。')]})
    with pytest.raises(MemoryEvidenceError):m.materialize(w.id,2,{'changes':[
        item(module='CHARACTERS',subject='林舟',field='nickname',value='夜猫',quote=introduction)]})
