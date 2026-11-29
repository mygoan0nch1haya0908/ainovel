from test_auto_correction_service import failed_review,proposal_for
from test_partial_approval_service import two_ready
from test_orchestrator import ready_project,session_factory,clock,response,make_orchestrator
from ainovel.providers.fake import FakeProvider
from ainovel.models import CorrectionCycle
import pytest


def test_proposal_and_recheck_are_two_calls_then_author_review(session,failed_review,session_factory,clock):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review
    s=AutomaticCorrectionService(session);cycle=s.authorize(w.id,w.revision,'author')
    s.start(cycle.id,cycle.revision,'author')
    provider=FakeProvider([response(proposal_for(body,summary,plan).model_dump(),100),
        response({'passed':True,'issues':[],'evidence_queries':[]},101)])
    result=make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id)
    session.expire_all()
    assert len(provider.requests)==1
    assert cycle.status=='APPLY' and not cycle.applied
    assert result.status=='PAUSED_AUTHOR_CONFIRMATION'
    s.confirm(cycle.id,w.revision,'author')
    result=make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id)
    session.expire_all()
    assert len(provider.requests)==2
    assert result.status=='AWAITING_CONTENT_APPROVAL'
    assert cycle.status=='DONE' and cycle.proposal_reserved and cycle.recheck_reserved
    assert cycle.proposal_attempt_id and cycle.recheck_attempt_id
    assert session.query(CorrectionCycle).count()==1


@pytest.mark.parametrize('failure',['timeout','invalid','recheck'])
def test_failed_cycle_stops_without_automatic_retry(session,failed_review,session_factory,clock,failure):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.providers.contracts import ProviderTimeout
    w,seg,body,summary,plan=failed_review
    s=AutomaticCorrectionService(session);cycle=s.authorize(w.id,w.revision,'author');s.start(cycle.id,cycle.revision,'author')
    p=proposal_for(body,summary,plan)
    if failure=='invalid':p.corrections[0].old_value='不存在'
    outputs=[ProviderTimeout('timeout')] if failure=='timeout' else [response(p.model_dump(),100)]
    if failure=='recheck':outputs.append(response({'passed':False,'issues':['仍需作者判断'],'evidence_queries':[]},101))
    provider=FakeProvider(outputs);o=make_orchestrator(session_factory,provider,clock)
    o.run_until_blocked(w.id);session.expire_all()
    if failure=='recheck':
        s.confirm(cycle.id,w.revision,'author')
        o.run_until_blocked(w.id);session.expire_all()
    assert cycle.status=='AUTHOR'
    assert len(provider.requests)==(2 if failure=='recheck' else 1)
    assert cycle.proposal_attempt_id is not None
    with pytest.raises(ValueError):s.start(cycle.id,cycle.revision,'author')
    o.run_until_blocked(w.id)
    assert len(provider.requests)==(2 if failure=='recheck' else 1)


def test_recover_saved_proposal_without_resending(session,failed_review,session_factory,clock,monkeypatch):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review;s=AutomaticCorrectionService(session)
    cycle=s.authorize(w.id,w.revision,'author');s.start(cycle.id,cycle.revision,'author')
    provider=FakeProvider([response(proposal_for(body,summary,plan).model_dump(),100),
        response({'passed':True,'issues':[],'evidence_queries':[]},101)])
    o=make_orchestrator(session_factory,provider,clock)
    with monkeypatch.context() as patch:
        def interrupted(*args):raise RuntimeError('process interrupted after save')
        patch.setattr(AutomaticCorrectionService,'after_completion',interrupted)
        with pytest.raises(RuntimeError):o.advance(w.id)
    session.expire_all()
    s.recover(cycle.id,w.revision,'author')
    s.confirm(cycle.id,w.revision,'author')
    o.run_until_blocked(w.id);session.expire_all()
    assert len(provider.requests)==2 and cycle.status=='DONE'


def test_explicit_retry_keeps_failed_cycle_and_requires_fresh_revision(session,failed_review,session_factory,clock):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.providers.contracts import ProviderTimeout
    w,seg,body,summary,plan=failed_review
    s=AutomaticCorrectionService(session)
    old=s.authorize(w.id,w.revision,'author');s.start(old.id,old.revision,'author')
    provider=FakeProvider([ProviderTimeout('timeout'),response(proposal_for(body,summary,plan).model_dump(),100)])
    o=make_orchestrator(session_factory,provider,clock)
    o.run_until_blocked(w.id);session.expire_all()
    revision=w.revision;old_attempt=old.proposal_attempt_id
    new=s.retry(old.id,revision,'author')
    assert new.id!=old.id and old.proposal_attempt_id==old_attempt and old.status=='AUTHOR'
    with pytest.raises(ValueError):s.retry(old.id,revision,'author')
    o.run_until_blocked(w.id);session.expire_all()
    assert len(provider.requests)==2 and new.status=='APPLY' and not new.applied


def test_confirm_grants_one_recheck_after_original_review_attempts_exhausted(session,failed_review,session_factory,clock):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.models import WorkflowStep
    w,seg,body,summary,plan=failed_review
    # The shared fixture edits the plan for name evidence; retain a valid approved-plan hash.
    from ainovel.services.author_revisions import fingerprint
    plan.content_hash=fingerprint(dict(kind=plan.kind,ordinal=plan.ordinal,text_content=plan.text_content,
        payload=plan.payload,visible_char_count=plan.visible_char_count))
    seg.plan_hash=plan.content_hash
    session.commit()
    s=AutomaticCorrectionService(session);cycle=s.authorize(w.id,w.revision,'author')
    review=session.get(WorkflowStep,cycle.review_step_id)
    review.attempt_count=2;session.commit()
    s.start(cycle.id,cycle.revision,'author')
    provider=FakeProvider([response(proposal_for(body,summary,plan).model_dump(),100),
        response({'passed':True,'issues':[],'evidence_queries':[]},101)])
    o=make_orchestrator(session_factory,provider,clock)
    o.run_until_blocked(w.id);session.expire_all()
    s.confirm(cycle.id,w.revision,'author')
    o.run_until_blocked(w.id);session.expire_all()
    assert len(provider.requests)==2 and cycle.status=='DONE'
    assert review.attempt_count==3
    assert w.status=='AWAITING_CONTENT_APPROVAL'


def test_confirm_insufficient_budget_does_not_apply_proposal(session,failed_review,session_factory,clock):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review
    s=AutomaticCorrectionService(session);cycle=s.authorize(w.id,w.revision,'author');s.start(cycle.id,cycle.revision,'author')
    provider=FakeProvider([response(proposal_for(body,summary,plan).model_dump(),100)])
    make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id);session.expire_all()
    w.model_call_limit=w.model_calls_used;session.commit()
    with pytest.raises(ValueError):s.confirm(cycle.id,w.revision,'author')
    session.expire_all()
    assert cycle.status=='APPLY' and not cycle.applied and len(provider.requests)==1
