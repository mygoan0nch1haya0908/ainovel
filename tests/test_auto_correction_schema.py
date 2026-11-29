import pytest
from pydantic import ValidationError


def evidence(**changes):
    return dict(source_type='chapter_draft',source_id='body',source_version='1',content_hash='a'*64,
                field_path='/body',start=0,end=2,quote='人物',**changes)


def test_new_summary_is_versioned_without_changing_legacy_contract():
    from ainovel.agents.correction_contracts import ChapterSummaryWithCharacters
    from ainovel.agents.contracts import ChapterSummaryDelta
    payload={'summary':'本章摘要','state_delta':{},'character_observations':[
        {'observation_key':'person-1','name':'人物','identity':'','entity_id':None,'evidence':[evidence()]}]}
    assert ChapterSummaryWithCharacters.model_validate(payload).character_observations[0].name=='人物'
    with pytest.raises(ValidationError): ChapterSummaryDelta.model_validate(payload)
    assert ChapterSummaryDelta.model_validate({'summary':'旧摘要','state_delta':{}}).summary=='旧摘要'


@pytest.mark.parametrize('change',[{'start':-1},{'end':0},{'quote':''},{'field_path':''},{'unexpected':True}])
def test_invalid_evidence_rejected(change):
    from ainovel.agents.correction_contracts import EvidenceRef
    value=evidence();value.update(change)
    with pytest.raises(ValidationError): EvidenceRef.model_validate(value)


@pytest.mark.parametrize('path',['','/','/body','/state_delta','/state_delta/a~2b'])
def test_correction_cannot_target_root_body_or_invalid_pointer(path):
    from ainovel.agents.correction_contracts import NameCorrection
    with pytest.raises(ValidationError):
        NameCorrection.model_validate(dict(summary_id='s',summary_hash='a'*64,path=path,old_value='错名',
            new_value='正名',entity_id=None,role='雇主',evidence=[evidence()]))
