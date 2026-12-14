"""Web API: GET /search and GET /health. A thin layer over secagent.search.

Start it with:  python -m secagent.cli serve   (then open http://127.0.0.1:8000/docs)
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.engine import Engine

from secagent import db, search as search_logic


def create_app(engine: Engine | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.engine = engine or db.make_engine()
        db.init_db(app.state.engine)
        yield
        if engine is None:
            app.state.engine.dispose()

    app = FastAPI(
        title="SEC Ownership Agent",
        description="Who owns what, from SEC filings: 5% holders, directors and officers, "
        "subsidiaries. Every row links to its source filing.",
        lifespan=lifespan,
    )

    @app.exception_handler(search_logic.SearchError)
    async def search_error(_request: Request, exc: search_logic.SearchError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    @app.get("/search")
    def search(
        request: Request,
        q: str = Query(..., description="Ticker, CIK, company, person, investor or subsidiary name"),
        kind: str = Query("auto", description="auto | holders | holdings | subsidiaries"),
        min_percent: float | None = Query(None, description="Only rows with at least this percent"),
        as_of: str = Query("latest", description="latest | a year like 2025 | all"),
        role: str | None = Query(None, description="e.g. holder_5pct, director, officer"),
    ) -> dict[str, Any]:
        with request.app.state.engine.connect() as conn:
            return search_logic.search(conn, q, kind, min_percent, as_of, role)

    @app.get("/health")
    def health(request: Request) -> dict[str, Any]:
        with request.app.state.engine.connect() as conn:
            return search_logic.health(conn)

    return app


app = create_app()
