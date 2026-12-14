"""FastAPI Application Entrypoint — serves REST/SSE APIs and unified macOS static SPA."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import threading
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend.config import APP_VERSION, FRONTEND_DIST_DIR, ensure_data_dirs
from backend.db import evaluate_setup_status, init_db
from backend.routers import chat_stream, projects, reports, settings

_LIFECYCLE_LOCK = threading.Lock()
_LIFECYCLE_SHUTDOWN = threading.Event()
_LIFECYCLE_STATE: dict[str, Any] = {
    "active_clients": 0,
    "has_ever_connected": False,
    "last_disconnect_at": None,
    "last_closing_beacon_at": None,
}


def reset_client_lifecycle() -> None:
    """Reset desktop client lifecycle counters (called on server startup & in tests)."""
    _LIFECYCLE_SHUTDOWN.clear()
    with _LIFECYCLE_LOCK:
        _LIFECYCLE_STATE["active_clients"] = 0
        _LIFECYCLE_STATE["has_ever_connected"] = False
        _LIFECYCLE_STATE["last_disconnect_at"] = None
        _LIFECYCLE_STATE["last_closing_beacon_at"] = None


def signal_lifecycle_shutdown() -> None:
    """Unblock any open /api/lifecycle/stream connections immediately during server shutdown."""
    _LIFECYCLE_SHUTDOWN.set()


def get_client_lifecycle_snapshot() -> dict[str, Any]:
    """Return a thread-safe snapshot of connected desktop UI client state."""
    with _LIFECYCLE_LOCK:
        return dict(_LIFECYCLE_STATE)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    reset_client_lifecycle()
    ensure_data_dirs()
    init_db()
    try:
        yield
    finally:
        signal_lifecycle_shutdown()


app = FastAPI(
    title="BidGuard 标书智检",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(settings.router)
app.include_router(projects.router)
app.include_router(chat_stream.router)
app.include_router(reports.router)


@app.get("/api/health")
async def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "app": "bidguard",
        "version": APP_VERSION,
        "configured": evaluate_setup_status().is_configured,
    }


@app.get("/api/lifecycle/stream", include_in_schema=False)
async def lifecycle_stream(request: Request) -> StreamingResponse:
    """Lightweight SSE presence channel used by the single-window desktop launcher."""
    with _LIFECYCLE_LOCK:
        _LIFECYCLE_STATE["active_clients"] += 1
        _LIFECYCLE_STATE["has_ever_connected"] = True

    async def _gen():
        try:
            yield 'event: hello\ndata: {"ok":true}\n\n'
            ticks = 0
            while not _LIFECYCLE_SHUTDOWN.is_set():
                if await request.is_disconnected():
                    break
                await asyncio.sleep(0.5)
                ticks += 1
                if ticks >= 30:
                    ticks = 0
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            with _LIFECYCLE_LOCK:
                _LIFECYCLE_STATE["active_clients"] = max(0, _LIFECYCLE_STATE["active_clients"] - 1)
                _LIFECYCLE_STATE["last_disconnect_at"] = time.monotonic()

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/lifecycle/closing", include_in_schema=False)
async def lifecycle_closing() -> dict[str, bool]:
    """Receive pagehide/beforeunload beacon when a desktop app window is closing."""
    with _LIFECYCLE_LOCK:
        _LIFECYCLE_STATE["last_closing_beacon_at"] = time.monotonic()
    return {"ok": True}


if FRONTEND_DIST_DIR.exists():
    assets_dir = FRONTEND_DIST_DIR / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    _FRONTEND_ROOT = FRONTEND_DIST_DIR.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        candidate = (FRONTEND_DIST_DIR / full_path).resolve()
        if full_path and candidate.is_file() and candidate.is_relative_to(_FRONTEND_ROOT):
            return FileResponse(candidate)
        index_html = FRONTEND_DIST_DIR / "index.html"
        if index_html.exists():
            return FileResponse(index_html)
        return JSONResponse({"detail": "Frontend not built yet"}, status_code=404)
