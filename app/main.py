"""Jodi: FastAPI app. Serves the API, the Sarvam voice hooks/tools and the dashboard on one port."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import api, tickets, voice_api
from app.config import ROOT, get_settings, load_dotenv
from app.seed import seed
from app.store import get_store

load_dotenv()
WEB = ROOT / "web"
log = logging.getLogger("jodi")


async def escalation_loop() -> None:
    while True:
        await asyncio.sleep(20)
        try:
            tickets.escalate_due(get_store())
        except Exception:  # never let the loop die
            log.exception("escalation check failed")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    store = get_store()
    if get_settings().seed_demo and not store.mothers():
        seed(store)
    task = asyncio.create_task(escalation_loop())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def create_app() -> FastAPI:
    app = FastAPI(title="Jodi", version="0.2.0", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.get("/api/status")
    def status() -> dict:
        s = get_settings()
        return {
            "extraction": "sarvam-105b" if s.llm_ready else "offline lexicon",
            "llm_key_set": s.llm_ready,
            "calls_ready": not s.calls_missing,
            "calls_missing": s.calls_missing,
            "voice_tools_secret_set": bool(s.tool_shared_secret),
        }

    app.include_router(api.router)
    app.include_router(voice_api.router)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB / "index.html")

    app.mount("/web", StaticFiles(directory=WEB), name="web")
    return app


app = create_app()
