"""HTML recovery navigation for read-only manuscript/history pages."""
from ainovel.web.routes import templates


def reading_not_found(request, message: str, *, project=None, workflow=None):
    # Links come only from successfully resolved records, not Referer/query input.
    return templates.TemplateResponse(
        request=request, name='reading_not_found.html', status_code=404,
        context={'message': message, 'project': project, 'workflow': workflow},
    )
