"""One opinion form, explicit provider consent, and an immutable diff preview."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import GenerationWorkflow, WorkflowStep, WorkflowArtifact, ModelAttempt, ReviewNote, WorkflowApprovalSegment
from ainovel.services.author_edits import AuthorEditService, open_edit, unfinished_recheck, editable_body, selected_bodies
from ainovel.services.partial_approval import PartialApprovalService, approved_through
from ainovel.web.routes import templates
from ainovel.web.security import csrf_token, require_csrf

router=APIRouter()


def edit_context(session,w):
    options=[]
    for ordinal in range(approved_through(session,w.id)+1,w.requested_chapters+1):
        body=editable_body(session,w.id,ordinal)
        if body: options.append({'ordinal':ordinal,'title':body.payload.get('title','')})
    pending=open_edit(session,w.id)
    latest=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.kind=='author_edit_request').order_by(WorkflowArtifact.created_at.desc()).limit(1))
    latest=unfinished_recheck(session,w.id) or latest
    rejected=session.scalar(select(WorkflowApprovalSegment).where(
        WorkflowApprovalSegment.workflow_id==w.id, WorkflowApprovalSegment.status=='REJECTED'
    ).order_by(WorkflowApprovalSegment.created_at.desc()).limit(1))
    if rejected and session.scalar(select(ReviewNote.id).where(ReviewNote.project_id==w.project_id,
            ReviewNote.source_key=='segment:'+rejected.id, ReviewNote.deleted.is_(True))):
        rejected=None
    return dict(edit_options=options,pending_edit=pending,latest_edit=latest,
                previous_feedback=rejected if rejected and rejected.artifact_manifest.get('author_feedback') else None)


def page(request,session,workflow_id,*,error=None,message=None,feedback='',ordinal=None,end_ordinal=None,status=200):
    w=session.get(GenerationWorkflow,workflow_id)
    if not w: raise HTTPException(404,'创作任务不存在')
    context=edit_context(session,w)
    edit=context['pending_edit'] or context['latest_edit']
    step=session.get(WorkflowStep,edit.step_id) if edit else None
    proposal=session.get(WorkflowArtifact,step.active_artifact_id) if step and step.active_artifact_id else None
    attempt=session.scalar(select(ModelAttempt).where(ModelAttempt.step_id==step.id)
        .order_by(ModelAttempt.attempt_number.desc()).limit(1)) if step else None
    can_recheck=bool(edit and edit.payload['status']=='APPLIED' and w.status in
        {'PAUSED_AUTHOR_CONFIRMATION','PAUSED_ATTEMPTS','PAUSED_PROVIDER','PAUSED_REVIEW','PAUSED_CONTEXT_OVERFLOW'})
    return templates.TemplateResponse(request=request,name='author_edit.html',status_code=status,
        context={**context,'workflow':w,'edit':edit,'edit_step':step,'proposal':proposal,
                 'attempt':attempt,'error':error,'message':message,'feedback':feedback,
                 'selected_ordinal':ordinal,'selected_end':end_ordinal,'can_recheck':can_recheck,'csrf_token':csrf_token(request)})


@router.get('/workflows/{workflow_id}/author-edit')
def read(workflow_id:str,request:Request,note_id:str|None=None,segment_id:str|None=None,session:Session=Depends(get_session)):
    if segment_id:
        w=session.get(GenerationWorkflow,workflow_id)
        context=edit_context(session,w) if w else {}
        segment=context.get('previous_feedback')
        if not segment or segment.id!=segment_id:
            raise HTTPException(404,'该次审阅意见已变化，请返回审阅页')
        numbers=[item['ordinal'] for item in context['edit_options']
                 if segment.start_ordinal<=item['ordinal']<=segment.end_ordinal]
        return page(request,session,w.id,feedback=segment.artifact_manifest['author_feedback'],
                    ordinal=numbers[0] if numbers else None,end_ordinal=numbers[-1] if len(numbers)>1 else None)
    if note_id:
        note=session.get(ReviewNote,note_id)
        w=session.get(GenerationWorkflow,workflow_id)
        if not w or not note or note.project_id!=w.project_id or note.deleted:
            raise HTTPException(404,'这条意见已删除或不属于当前项目')
        from ainovel.services.memory_first import MemoryFirstService
        memory=MemoryFirstService(session)
        numbers=[item['ordinal'] for item in edit_context(session,w)['edit_options']
                 if note.start_chapter and note.start_chapter<=memory.chapter_number(w,item['ordinal'])<=note.end_chapter]
        return page(request,session,workflow_id,feedback=note.body,ordinal=numbers[0] if numbers else None,
                    end_ordinal=numbers[-1] if len(numbers)>1 else None)
    return page(request,session,workflow_id)


@router.post('/workflows/{workflow_id}/author-edit')
def submit(workflow_id:str,request:Request,expected_revision:int=Form(...),ordinal:int=Form(...),
           end_ordinal:int|None=Form(None),feedback:str=Form(''),action:str=Form('save'),provider_consent:str=Form(''),
           session:Session=Depends(get_session),_csrf=Depends(require_csrf)):
    if action not in {'save','propose'}: raise HTTPException(422,'未知操作')
    try:
        w=session.get(GenerationWorkflow,workflow_id)
        if not w: raise HTTPException(404,'创作任务不存在')
        if action=='save':
            from ainovel.services.review_notes import ReviewNotes
            from ainovel.services.memory_first import MemoryFirstService
            end=ordinal if end_ordinal is None else end_ordinal
            selected_bodies(session,w,ordinal,end)
            number=MemoryFirstService(session).chapter_number(w,ordinal)
            ReviewNotes(session).add(w.project_id,feedback,number,MemoryFirstService(session).chapter_number(w,end))
            return page(request,session,w.id,message='意见已保存，尚未修改正文。可继续提交给 AI 生成局部修改差异。',
                        feedback=feedback,ordinal=ordinal,end_ordinal=end_ordinal)
        if provider_consent!='yes': raise ValueError('请勾选授权本次局部修改提案调用，可能产生费用')
        AuthorEditService(session).prepare(workflow_id,expected_revision,ordinal,feedback,end_ordinal)
    except (ValueError,PermissionError) as error:
        session.rollback()
        return page(request,session,workflow_id,error=str(error),feedback=feedback,ordinal=ordinal,end_ordinal=end_ordinal,status=422)
    session.rollback()
    # One advance, never a writing/retry loop. All requests use existing claims and budgets.
    try: request.app.state.orchestrator_factory().advance(workflow_id)
    except (ValueError,PermissionError):
        return page(request,session,workflow_id,error='提案调用未完成。正文未改变；请刷新查看结果，不要重复提交。',status=422)
    return RedirectResponse(f'/workflows/{workflow_id}/author-edit',303)


@router.post('/workflows/{workflow_id}/author-edit/{request_id}/{action}')
def decision(workflow_id:str,request_id:str,action:str,request:Request,expected_revision:int=Form(...),
             provider_consent:str=Form(''),session:Session=Depends(get_session),_csrf=Depends(require_csrf)):
    row=session.get(WorkflowArtifact,request_id)
    if not row or row.workflow_id!=workflow_id or row.kind!='author_edit_request':
        raise HTTPException(404,'修改请求不存在')
    try:
        service=AuthorEditService(session)
        if action=='discard': service.discard(row.id,expected_revision)
        elif action=='adopt': service.adopt(row.id,expected_revision)
        elif action=='recheck':
            if row.payload['status']!='APPLIED': raise ValueError('请先采用修改，再重新检查')
            if provider_consent!='yes': raise ValueError('请授权重新检查，可能产生费用')
            service.start_recheck(row.id,expected_revision)
            session.rollback()
            request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
        else: raise HTTPException(404,'操作不存在')
    except (ValueError,PermissionError) as error:
        session.rollback()
        return page(request,session,workflow_id,error=str(error),status=422)
    if action in {'discard','recheck'}:
        return RedirectResponse(f'/workflows/{workflow_id}/partial-review',303)
    return RedirectResponse(f'/workflows/{workflow_id}/author-edit',303)
