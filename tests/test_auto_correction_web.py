from test_orchestrator import ready_project,session_factory,clock,make_orchestrator,response
from test_partial_approval_service import two_ready
from test_auto_correction_service import failed_review,proposal_for
from test_workflow_web import csrf
from ainovel.models import ModelAttempt,CorrectionCycle
from ainovel.providers.fake import FakeProvider


def test_page_does_not_call_model_and_actions_require_consent(client,session,failed_review,session_factory,clock):
    w,seg,body,summary,plan=failed_review
    path=f'/workflows/{w.id}/automatic-correction';before=session.query(ModelAttempt).count()
    page=client.get(path)
    assert page.status_code==200 and '最多新增 2 次' in page.text
    assert session.query(ModelAttempt).count()==before
    data={'expected_revision':w.revision}
    assert client.post(path+'/enable',data=data).status_code==403
    data['csrf_token']=csrf(client,path)
    assert client.post(path+'/enable',data=data).status_code==422
    provider=FakeProvider([response(proposal_for(body,summary,plan).model_dump(),100),response({'passed':True,'issues':[],'evidence_queries':[]},101)])
    client.app.state.orchestrator_factory=lambda:make_orchestrator(session_factory,provider,clock)
    data['provider_consent']='yes'
    assert client.post(path+'/enable',data=data,follow_redirects=False).status_code==303
    assert len(provider.requests)==1
    assert client.post(path+'/enable',data=data,follow_redirects=False).status_code==422
    assert len(provider.requests)==1
    page=client.get(path)
    assert '新名' in page.text and '旧名' in page.text
    session.expire_all()
    cycle=session.query(CorrectionCycle).filter_by(workflow_id=w.id).one()
    data={'expected_revision':w.revision,'csrf_token':csrf(client,path)}
    endpoint=f'/correction-cycles/{cycle.id}/confirm'
    assert client.post(endpoint,data=data).status_code==422
    data['provider_consent']='yes'
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==303
    assert len(provider.requests)==2
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==422


def test_failed_proposal_has_retry_and_main_page_action(client,session,failed_review,session_factory,clock):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.providers.contracts import ProviderTimeout
    w,seg,body,summary,plan=failed_review
    service=AutomaticCorrectionService(session)
    old=service.authorize(w.id,w.revision,'author');service.start(old.id,old.revision,'author')
    provider=FakeProvider([ProviderTimeout('timeout'),response(proposal_for(body,summary,plan).model_dump(),100)])
    orchestrator=make_orchestrator(session_factory,provider,clock)
    orchestrator.run_until_blocked(w.id);session.expire_all()
    client.app.state.orchestrator_factory=lambda:orchestrator
    path=f'/workflows/{w.id}/automatic-correction'
    page=client.get(path)
    assert '未生成可用纠错提案' in page.text
    assert f'/correction-cycles/{old.id}/retry' in page.text
    main=client.get(f'/workflows/{w.id}')
    assert '处理纠错并继续本批创作' in main.text
    endpoint=f'/correction-cycles/{old.id}/retry'
    data={'expected_revision':w.revision,'csrf_token':csrf(client,path)}
    assert client.post(endpoint,data=data).status_code==422
    assert len(provider.requests)==1
    data['provider_consent']='yes'
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==303
    assert len(provider.requests)==2
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==422
