"""Subapplication factory: a single mount is the only change required in AI Box."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from app.core.erp.settings import Settings
from app.core.erp.runtimes import Runtimes
from app.core.errors import EscalationError
from app.modules.groups import erp_api as groups, erp_clusters as clusters
from app.core.erp import workspace
from app.core.erp import admin
from app.modules.master_report import erp_api as reports
from app.modules.logistics import erp_api as logistics
from app.modules.groups import erp_ingest as internal
from app.modules.performance import erp_api as performance
from app.core.erp import presets
from app.modules.quick_report import erp_api as quick
from app.modules.master_report import erp_saved as saved
from app.core.events import erp_routes
from app.modules.ai_chat import erp_api as ai_chat
from app.modules.admin import erp_api as admin_workspace


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    runtimes = Runtimes(settings)
    if settings.identity_mode == "header":
        logging.getLogger("escalation_analyst").warning(
            "Escalation identity uses trusted headers (development only); use signed mode in production")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        runtimes.start()
        try:
            yield
        finally:
            runtimes.close()

    app = FastAPI(title="Escalation Analyst", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.runtimes = runtimes
    if settings.legacy_owner_id:
        app.state.runtime = runtimes.get(settings.legacy_owner_id)

    @app.exception_handler(EscalationError)
    async def domain_error(_: Request, exc: EscalationError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):
        return JSONResponse(
            {
                "error": "Invalid request",
                "fields": [
                    {"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()[:20]
                ],
            },
            status_code=400,
        )

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception):
        logging.getLogger("escalation_analyst").exception("Escalation request failed", exc_info=exc)
        return JSONResponse({"error": "Escalation service temporarily unavailable"}, status_code=500)

    for router in (
        erp_routes.router,
        groups.router,
        clusters.router,
        workspace.router,
        admin.router,
        reports.router,
        logistics.router,
        internal.router,
        performance.router,
        presets.router,
        quick.router,
        saved.router,
        ai_chat.router,
        admin_workspace.router,
    ):
        app.include_router(router)
    return app


def install(host: FastAPI) -> FastAPI:
    """Mount without changing host routes, error handlers, prompts or database storage."""
    module = create_app()
    host.mount("/api/escalation", module, name="escalation_analyst")
    # Mounted subapplications do not receive host lifespan events automatically.
    host_lifespan = host.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with host_lifespan(app) as state:
            async with module.router.lifespan_context(module):
                yield state

    host.router.lifespan_context = lifespan
    return module
