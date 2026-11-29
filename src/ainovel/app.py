from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
from itsdangerous import URLSafeSerializer
from openai import OpenAI
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ainovel.agents.runner import AgentRunner
from ainovel.config import Settings
from ainovel.db import create_engine_for_url, create_session_factory, database_readiness
from ainovel.providers.demo import DemoFakeProvider
from ainovel.providers.ollama import OllamaProvider
from ainovel.providers.openai import OpenAIProvider
from ainovel.providers.qwen import QwenProvider
from ainovel.providers.registry import ProviderRegistry
from ainovel.services.model_profiles import ModelProfileService
from ainovel.services.provider_resolution import ProviderResolver
from ainovel.security.secret_vault import SecretVault
from ainovel.workflows.orchestrator import WorkflowOrchestrator
from ainovel.services.workflows import DEFAULT_BUDGETS


PROVIDER_CONTEXT_WINDOW_CEILING = 16_000
PROVIDER_OUTPUT_TOKEN_CEILING = 4_000


def _loopback_provider_url(value: str) -> str:
    parsed = urlsplit(value)
    host = parsed.hostname
    if parsed.scheme not in {"http", "https"} or host is None:
        raise ValueError("Ollama base URL must be an HTTP loopback URL")
    try:
        is_loopback = ip_address(host).is_loopback
    except ValueError:
        is_loopback = host.casefold() == "localhost"
    if not is_loopback:
        raise ValueError("Ollama base URL must use a loopback host")
    return value.rstrip("/")


def _default_provider_registry(
    settings: Settings,
    *,
    qwen_context_window_ceiling: int = PROVIDER_CONTEXT_WINDOW_CEILING,
    qwen_output_token_ceiling: int = PROVIDER_OUTPUT_TOKEN_CEILING,
) -> ProviderRegistry:
    ollama_base_url = _loopback_provider_url(settings.ollama_base_url)
    api_key = (
        settings.openai_api_key.get_secret_value()
        if settings.openai_api_key is not None
        else None
    )
    allow_openai = bool(settings.allow_real_openai and api_key)
    qwen_api_key = (
        settings.qwen_api_key.get_secret_value()
        if settings.qwen_api_key is not None
        else None
    )

    def ollama_provider() -> OllamaProvider:
        return OllamaProvider(
            httpx.Client(
                timeout=settings.provider_timeout_seconds,
                trust_env=False,
            ),
            ollama_base_url,
            context_window_limit=PROVIDER_CONTEXT_WINDOW_CEILING,
            max_output_tokens_limit=PROVIDER_OUTPUT_TOKEN_CEILING,
        )

    def openai_provider() -> OpenAIProvider:
        client_options: dict[str, object] = {
            "api_key": api_key or "not-configured",
            "timeout": settings.provider_timeout_seconds,
            "max_retries": 0,
        }
        if settings.openai_base_url:
            client_options["base_url"] = settings.openai_base_url
        return OpenAIProvider(
            OpenAI(**client_options),
            allow_real_calls=allow_openai,
            context_window_limit=PROVIDER_CONTEXT_WINDOW_CEILING,
            max_output_tokens_limit=PROVIDER_OUTPUT_TOKEN_CEILING,
        )

    def qwen_provider() -> QwenProvider:
        return QwenProvider(
            OpenAI(
                api_key=qwen_api_key or "not-configured",
                base_url=settings.qwen_base_url,
                timeout=settings.provider_timeout_seconds,
                max_retries=0,
            ),
            allow_real_calls=settings.allow_real_qwen,
            context_window_limit=qwen_context_window_ceiling,
            max_output_tokens_limit=qwen_output_token_ceiling,
            api_key_configured=bool(qwen_api_key),
        )

    return ProviderRegistry(
        {
            "fake": DemoFakeProvider,
            "ollama": ollama_provider,
            "openai": openai_provider,
            "qwen": qwen_provider,
        }
    )


def create_app(
    database_url: str | None = None,
    provider_registry: ProviderRegistry | None = None,
    *,
    orchestrator_request_timeout_seconds: float = 60.0,
    writer_request_timeout_seconds: float | None = None,
    coverage_request_timeout_seconds: float | None = None,
    summary_request_timeout_seconds: float | None = None,
    profile_vault: SecretVault | None = None,
    profile_transport=None,
    provider_resolver: ProviderResolver | None = None,
) -> FastAPI:
    from ainovel.providers.request_diagnostics import configure_telemetry
    configure_telemetry()
    settings = Settings(database_url=database_url) if database_url else Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        engine.dispose()

    engine = create_engine_for_url(settings.database_url)
    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    from ainovel.providers.request_diagnostics import operation_context
    from uuid import uuid4
    @app.middleware('http')
    async def correlate_model_calls(request,call_next):
        token=operation_context.set(str(uuid4()))
        try:
            return await call_next(request)
        finally:
            from ainovel.providers.request_diagnostics import send_metrics
            send_metrics.close_operation(operation_context.get())
            operation_context.reset(token)
    session_secret = settings.session_secret or token_urlsafe(32)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.provider_registry = provider_registry or _default_provider_registry(settings)
    app.state.profile_vault = profile_vault
    app.state.model_profile_service_factory = lambda session: ModelProfileService(
        session, vault=profile_vault
    )
    app.state.provider_resolver = provider_resolver or ProviderResolver(
        app.state.session_factory, app.state.provider_registry,
        vault=profile_vault, transport=profile_transport,
    )
    app.state.workflow_budgets = DEFAULT_BUDGETS
    orchestrator = WorkflowOrchestrator(
        app.state.session_factory,
        app.state.provider_registry,
        AgentRunner(),
        request_timeout_seconds=orchestrator_request_timeout_seconds,
        writer_request_timeout_seconds=writer_request_timeout_seconds,
        coverage_request_timeout_seconds=coverage_request_timeout_seconds,
        summary_request_timeout_seconds=summary_request_timeout_seconds,
        provider_resolver=app.state.provider_resolver,
    )
    app.state.orchestrator_factory = lambda: orchestrator
    app.state.csrf_signer = URLSafeSerializer(session_secret, salt="ainovel-csrf")
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        same_site="strict",
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )
    app.mount(
        "/static",
        StaticFiles(directory=str(Path(__file__).resolve().parent / "static")),
        name="static",
    )

    from ainovel.web.routes import router as web_router
    from ainovel.web.workflow_routes import router as workflow_router
    from ainovel.web.memory_routes import router as memory_router
    from ainovel.web.memory_extraction_routes import router as memory_extraction_router
    from ainovel.web.stage_routes import router as stage_router
    from ainovel.web.model_profile_routes import router as model_profile_router

    app.include_router(web_router)
    from ainovel.web.content_management_routes import router as content_management_router
    app.include_router(content_management_router)
    @app.middleware('http')
    async def removed_content_links(request, call_next):
        parts = request.url.path.strip('/').split('/')
        if len(parts) >= 2 and parts[0] in ('workflows', 'memory-extractions'):
            from ainovel.models import GenerationWorkflow, MemoryExtractionJob
            model = GenerationWorkflow if parts[0] == 'workflows' else MemoryExtractionJob
            with app.state.session_factory() as session:
                row = session.get(model, parts[1])
                removed = row and getattr(row, 'last_error_code' if model is GenerationWorkflow else 'error_code') == 'content_removed'
                if removed:
                    if request.method == 'GET':
                        from fastapi.responses import RedirectResponse
                        return RedirectResponse(f'/projects/{row.project_id}/content-management', status_code=303)
                    return JSONResponse({'detail':'该任务的正文已清理，请返回项目新建任务；意见仍保留。'},status_code=409)
        return await call_next(request)
    from ainovel.web.reading_routes import router as reading_router
    app.include_router(reading_router)
    app.include_router(workflow_router)
    from ainovel.web.artifact_routes import router as artifact_router
    app.include_router(artifact_router)
    from ainovel.web.partial_approval_routes import router as partial_approval_router
    app.include_router(partial_approval_router)
    from ainovel.web.author_edit_routes import router as author_edit_router
    app.include_router(author_edit_router)
    from ainovel.web.automatic_correction_routes import router as automatic_correction_router
    app.include_router(automatic_correction_router)
    from ainovel.web.character_backfill_routes import router as character_backfill_router
    app.include_router(character_backfill_router)
    from ainovel.web.revision_routes import router as revision_router
    app.include_router(revision_router)
    app.include_router(memory_router)
    app.include_router(memory_extraction_router)
    app.include_router(stage_router)
    app.include_router(model_profile_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ready"}

    @app.get("/ready")
    def ready() -> object:
        is_ready, detail = database_readiness(engine)
        if not is_ready:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "detail": detail},
            )
        return {"status": "ready"}

    return app


app = create_app()
