from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.reports import router as reports_router
from app.api.search import router as search_router
from app.api.sessions import router as sessions_router
from app.storage.database import database_is_ready


STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="Personal Report Agent")
app.include_router(reports_router)
app.include_router(search_router)
app.include_router(sessions_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}

@app.get("/api/ready", response_model=None)
def ready() -> dict[str, str] | JSONResponse:
    if not database_is_ready():
        return JSONResponse(status_code=503, content={"status": "not_ready", "database": "unavailable"})
    return {"status": "ready", "database": "ok"}
