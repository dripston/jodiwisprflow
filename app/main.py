"""Jodi: FastAPI app. Serves the API and the dashboard (web/) on one port."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import ROOT, get_settings

WEB = ROOT / "web"


def create_app() -> FastAPI:
    app = FastAPI(title="Jodi", version="0.2.0")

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

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB / "index.html")

    app.mount("/web", StaticFiles(directory=WEB), name="web")
    return app


app = create_app()
