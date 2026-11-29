"""Evidence-bound local repair UI. GET never writes or calls a provider."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import GenerationWorkflow
from ainovel.services.memory_first import MemoryFirstService
from ainovel.services.partial_approval import PartialApprovalService
from ainovel.services.creation_first import enabled as creation_first_enabled
from ainovel.agents.memory_evidence import MemoryEvidenceError, issue_detail
from ainovel.web.routes import templates
from ainovel.web.security import csrf_token, require_csrf

router=APIRouter()


def render(request,session,w,ordinal,saved,changes=None,names=None,error=None,status=200):
    changes=saved['patch']['changes'] if changes is None else changes
    rows=[]; service=MemoryFirstService(session)
    for i,item in enumerate(changes):
        issue=''
        try: service.materialize(w.id,ordinal,{'changes':[item]},author_names={0:(names or {}).get(i,'')})
        except MemoryEvidenceError as exc: issue=issue_detail({'code':exc.code,'index':i})
        except ValueError: issue='请检查该条目的分类、字段和内容长度。'
        rows.append({'index':i,'item':item,'issue':issue,'quoted_name':(names or {}).get(i,'')})
    return templates.TemplateResponse(request=request,name='memory_recovery.html',status_code=status,context={
        'workflow':w,'ordinal':ordinal,'saved':saved,'rows':rows,'error':error,
        'creation_first_enabled':creation_first_enabled(session,w.id),
        'already_recovered':service.recovery_report(w.id,ordinal) is not None,
        'body':service.body(w.id,ordinal).text_content,'csrf_token':csrf_token(request)})


def result_page(request,session,w,ordinal,report):
    from ainovel.services.workflows import WorkflowService
    return templates.TemplateResponse(request=request,name='memory_recovery_result.html',context={
        'workflow':w,'ordinal':ordinal,'report':report,'csrf_token':csrf_token(request),
        'can_resume':WorkflowService(session).can_resume(w.id)})


@router.get('/workflows/{workflow_id}/memory-recovery/{ordinal}')
def read(workflow_id:str,ordinal:int,request:Request,session:Session=Depends(get_session)):
    w=session.get(GenerationWorkflow,workflow_id)
    saved=MemoryFirstService(session).recovery(workflow_id,ordinal) if w else None
    if not saved:
        report=MemoryFirstService(session).recovery_report(workflow_id,ordinal) if w else None
        if report:
            if request.query_params.get('edit')=='1':
                saved=MemoryFirstService(session).recovery(workflow_id,ordinal,completed=True)
                if not saved:return RedirectResponse(f'/workflows/{workflow_id}#workflow-next-step',303)
                return render(request,session,w,ordinal,saved)
            return result_page(request,session,w,ordinal,report)
        return RedirectResponse(f'/workflows/{workflow_id}#workflow-next-step',303)
    return render(request,session,w,ordinal,saved)


@router.post('/workflows/{workflow_id}/memory-recovery/{ordinal}/automatic')
def automatic(workflow_id:str,ordinal:int,request:Request,expected_revision:int=Form(...),
        attempt_id:str=Form(...),body_hash:str=Form(...),session:Session=Depends(get_session),_csrf=Depends(require_csrf)):
    service=MemoryFirstService(session);w=session.get(GenerationWorkflow,workflow_id)
    saved=service.recovery(workflow_id,ordinal) if w else None
    if not saved or saved['body_hash']!=body_hash:
        return RedirectResponse(f'/workflows/{workflow_id}/memory-recovery/{ordinal}',303)
    try:service.recover_creation_first(w.id,ordinal,expected_revision,attempt_id)
    except ValueError:
        session.rollback()
        return render(request,session,w,ordinal,saved,error='未整理：版本或正文已变化，或任务仍在运行。请刷新后重试。',status=409)
    return RedirectResponse(f'/workflows/{w.id}/memory-recovery/{ordinal}',303)


@router.post('/workflows/{workflow_id}/memory-recovery/{ordinal}')
async def save(workflow_id:str,ordinal:int,request:Request,session:Session=Depends(get_session),_csrf=Depends(require_csrf)):
    w=session.get(GenerationWorkflow,workflow_id)
    service=MemoryFirstService(session);saved=(service.recovery(workflow_id,ordinal)
        or service.recovery(workflow_id,ordinal,completed=True)) if w else None
    if not saved: raise HTTPException(409,'待修复结果已变化，请返回工作流刷新；不会覆盖已保存结果。')
    form=await request.form(); changes=[];names={}
    try:
        for i,old in enumerate(saved['patch']['changes']):
            item={k:str(form.get(f'{k}_{i}','')) for k in ('module','subject','field','value','quote')}
            item['active']=form.get(f'active_{i}')=='true'
            item['entity_id']=str(form.get(f'entity_id_{i}','')) or None
            changes.append(item)
            if form.get(f'confirm_name_{i}')=='yes': names[i]=str(form.get(f'quoted_name_{i}','')).strip()
        if (form.get('confirm')!='yes' or form.get('attempt_id')!=saved['attempt_id']
                or form.get('body_hash')!=saved['body_hash'] or int(form.get('expected_revision','0'))!=w.revision
                or any(form.get(f'active_{i}') not in ('true','false') for i in range(len(changes)))):
            raise ValueError('stale, incomplete or unconfirmed repair')
        PartialApprovalService(session).confirm_summary(w.id,ordinal,w.revision,saved['body_hash'],'',
            {'_memory_version':1,'changes':changes},'author',_author_names=names)
    except (ValueError,PermissionError) as exc:
        session.rollback()
        error=issue_detail(exc.issue) if isinstance(exc,MemoryEvidenceError) else '未保存：请核对条目、确认勾选和版本。若版本已变化，请重新打开页面。'
        return render(request,session,w,ordinal,saved,changes or None,names,error,422)
    return RedirectResponse(f'/workflows/{w.id}#workflow-next-step',status_code=303)
