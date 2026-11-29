from copy import deepcopy
import pytest


def test_name_leaf_changes_only_exact_target():
    from ainovel.services.correction_validation import replace_name_leaf
    payload={'summary':'旧名来到现场','state_delta':{'case':{'雇主':'旧名'},'other':'旧名'}}
    before=deepcopy(payload)
    result=replace_name_leaf(payload,'/state_delta/case/雇主','旧名','新名')
    assert result['state_delta']['case']['雇主']=='新名'
    assert result['state_delta']['other']=='旧名'
    assert payload==before


@pytest.mark.parametrize('path,old',[
    ('/body','旧名'),('/state_delta/case','旧名'),('/state_delta/missing','旧名'),
    ('/state_delta/case/雇主','不匹配'),('/summary','旧名'),
])
def test_unsafe_or_ambiguous_target_refused(path,old):
    from ainovel.services.correction_validation import replace_name_leaf
    with pytest.raises(ValueError):
        replace_name_leaf({'summary':'旧名来到现场','state_delta':{'case':{'雇主':'旧名'}}},path,old,'新名')


@pytest.mark.parametrize('quote,expected',[
    ('雇主：新名',True),('雇主: 新名。',True),('新名出现了，雇主没有说话',False),
    ('雇主：新名字',False),('雇主：新名（别名旧名）',False),
    ('雇主：新名，另一位雇主：其他人',False),
])
def test_role_evidence_requires_unambiguous_binding(quote,expected):
    from ainovel.services.correction_validation import explicit_role_binding
    assert explicit_role_binding(quote,'雇主','新名','旧名') is expected


def test_json_pointer_escape_is_decoded_once():
    from ainovel.services.correction_validation import replace_name_leaf
    payload={'summary':'摘要','state_delta':{'a/b':{'~name':'旧名'}}}
    assert replace_name_leaf(payload,'/state_delta/a~1b/~0name','旧名','新名')['state_delta']['a/b']['~name']=='新名'
