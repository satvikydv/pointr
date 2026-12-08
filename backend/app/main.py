import json
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from app.config import settings
from app.routes import analyze, agent, auth
from app.security import verify_client_key


def check_accounts_config():
    """Refuses to start with accounts on but unsafe or incomplete settings,
    rather than failing on the first sign-in."""
    if len(settings.session_secret) < 32:
        raise RuntimeError("ACCOUNTS_ENABLED needs SESSION_SECRET of at least 32 characters")
    if not settings.database_url:
        raise RuntimeError("ACCOUNTS_ENABLED needs DATABASE_URL")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """With accounts enabled: connect to Postgres, create the schema, start
    the ledger writer and the billing sink. With them off, nothing at all."""
    if not settings.accounts_enabled:
        yield
        return
    from app.accounts import billing, runtime
    from app.accounts.ledger import LedgerWriter
    from app.accounts.store import PgStore
    from app.services import usage

    check_accounts_config()
    store = await PgStore.connect(settings.database_url)
    await store.migrate()
    runtime.state.store = store
    runtime.state.ledger = LedgerWriter(store)
    runtime.state.ledger.start()
    usage.add_sink(billing.sink)
    try:
        yield
    finally:
        usage.remove_sink(billing.sink)
        await runtime.state.ledger.stop()
        await store.close()


app = FastAPI(title="Pointr API", lifespan=lifespan)

# The model-backed routes — the only ones whose latency is worth watching,
# since everything else here is either instant or a health check.
_TIMED_PATHS = {
    "/api/analyze-screen-stream",
    "/api/agent/task",
    "/api/agent/step",
}


@app.middleware("http")
async def log_request_timing(request: Request, call_next):
    """Structured stdout timing for the model-backed routes.

    Deliberately local-only: one JSON line per request to stdout (picked up
    by `docker compose logs`), no forwarding anywhere. Client-side PostHog
    events already cover product usage, and request bodies here carry
    screenshots, queries and BYOK keys — none of which should ever leave
    the server. Only the path, status and duration are recorded.
    """
    if request.url.path not in _TIMED_PATHS:
        return await call_next(request)

    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        print(json.dumps({
            "event": "request_timing",
            "path": request.url.path,
            "method": request.method,
            "status": status,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }), flush=True)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(analyze.router, prefix="/api", dependencies=[Depends(verify_client_key)])
app.include_router(agent.router, prefix="/api/agent", dependencies=[Depends(verify_client_key)])
# Sign-in pages are opened by the browser, so they carry no client key; the
# app-facing auth endpoints check it themselves. All 404 while accounts are
# disabled.
app.include_router(auth.router)
app.include_router(auth.me_router, prefix="/api", dependencies=[Depends(verify_client_key)])

@app.get("/health")
def health():
    # `accounts` tells the desktop app whether to offer sign-in at all.
    return {"status": "ok", "accounts": settings.accounts_enabled}
