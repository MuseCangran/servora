"""API composition and authentication; durable execution lives in application services."""

import asyncio
import json
import os
import hmac
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from servora.application.service import ApplicationService
from servora.state.store import Conflict, Forbidden


DEMO_ACCOUNTS = {
    "servora-demo-alice-token": {
        "actor_id": "alice",
        "tenant_id": "demo",
        "role": "customer",
    },
    "servora-demo-bob-token": {
        "actor_id": "bob",
        "tenant_id": "demo",
        "role": "customer",
    },
    "servora-demo-operator-token": {
        "actor_id": "alice",
        "tenant_id": "demo",
        "role": "operator",
    },
}
DEMO_ACCOUNTS['servora-demo-support-token'] = {'actor_id':'support', 'tenant_id':'demo', 'role':'support'}



def create_app(root=None, service=None, worker_enabled=None):
    mode = os.getenv("SERVORA_PROFILE", "demo")
    raw = os.getenv("SERVORA_API_TOKENS")
    if mode == "production" and not raw:
        raise ValueError("production requires SERVORA_API_TOKENS")
    accounts = json.loads(raw) if raw else DEMO_ACCOUNTS
    if not isinstance(accounts, dict) or not accounts:
        raise ValueError("invalid token configuration")
    for token, account in accounts.items():
        if len(token) < 20 or not all(
            account.get(k) for k in ("actor_id", "tenant_id", "role")
        ):
            raise ValueError("invalid account configuration")
    if any(a['role'] not in {'customer','support','operator'} for a in accounts.values()):
        raise ValueError('invalid account role')
    if service is None:
        provider = None
        if os.getenv("SERVORA_PROVIDER", "scripted") != "scripted":
            if (
                os.getenv("SERVORA_PROVIDER") != "anthropic"
                or not os.getenv("SERVORA_ALLOW_MODEL") == "1"
            ):
                raise ValueError("real model requires explicit enable")
            from servora.runtime.provider import AnthropicProvider

            provider = AnthropicProvider(
                os.environ["ANTHROPIC_MODEL"],
                os.environ["ANTHROPIC_API_KEY"],
                os.getenv("ANTHROPIC_BASE_URL"),
            )
        service = ApplicationService(
            root or os.getenv("SERVORA_DATA_DIR") or Path(".runtime") / mode,
            provider,
            knowledge_embedding=os.getenv("SERVORA_KNOWLEDGE_EMBEDDING", "hash"),
            retrieval_mode=os.getenv("SERVORA_RETRIEVAL_MODE", "dense"),
        )
    fault = os.getenv('SERVORA_DEMO_FAULT')
    if fault:
        if mode != 'demo' or fault != 'lost_cancel_response' or not service.provider.model.startswith('scripted'):
            raise ValueError('fault injection requires explicit scripted demo sandbox')
        from servora.application.demo_faults import LoseCancelResponse
        service.backend = LoseCancelResponse(service.backend)
    from contextlib import asynccontextmanager
    from servora.application.jobs import Jobs
    jobs = Jobs(service)
    from servora.application.branches import Branches
    from evaluation.catalog import EvaluationCatalog
    branches = Branches(service)
    evaluations = EvaluationCatalog(service.store)
    async def serve_branches():
        while True:
            await branches.tick()
            await asyncio.sleep(.1)
    @asynccontextmanager
    async def lifespan(app):
        enabled = worker_enabled if worker_enabled is not None else os.getenv('SERVORA_EMBEDDED_WORKER','1') == '1'
        task = asyncio.create_task(jobs.serve()) if enabled else None
        branch_task = asyncio.create_task(serve_branches()) if enabled else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                branch_task.cancel()
                await asyncio.gather(task, branch_task, return_exceptions=True)
    app = FastAPI(title="Servora 务行", version="0.5.0", lifespan=lifespan)
    app.state.jobs = jobs
    app.state.branches = branches
    app.state.evaluations = evaluations
    app.state.mode = mode
    app.state.service = service

    @app.middleware("http")
    async def authenticate(request, call_next):
        if request.url.path in ("/health", "/docs", "/openapi.json"):
            return await call_next(request)
        auth = request.headers.get("Authorization", "")
        account = next(
            (
                a
                for t, a in accounts.items()
                if hmac.compare_digest(auth, "Bearer " + t)
            ),
            None,
        )
        if not account:
            return JSONResponse({"detail": "需要有效 Bearer Token"}, status_code=401)
        request.state.account = account
        return await call_next(request)

    @app.exception_handler(Conflict)
    async def conflict(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(Forbidden)
    async def forbidden(request, error):
        return JSONResponse({"detail": str(error)}, status_code=403)

    @app.exception_handler(ValueError)
    async def invalid_input(request, error):
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "mode": mode,
            "provider": service.provider.model,
            "storage": "sqlite",
            "mcp": "stdio-on-demand",
        }

    from api import routes_chat, routes_runs, routes_knowledge, routes_operations
    for module in (routes_chat, routes_runs, routes_knowledge, routes_operations):
        app.include_router(module.router)
    return app
