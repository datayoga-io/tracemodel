"""The studio's API and the page that uses it.

    GET  /api/model      the definition: dimensions, items, checks and the views the grid offers
    GET  /api/cells      every cell's value, and which have changes not yet committed
    POST /api/cells/items  the same for the items named ({items: [...]}): what the page asks for the table it shows
    POST /api/query      a pivot of measures over dimensions, with filters: {measures, rows, columns, where, how}
    GET  /api/queries    the saved queries (the page lists them as views), POST /api/queries keeps one, DELETE /api/queries/x drops it
    GET  /api/cell       one cell with its source and history, or its formula and what it read
    GET  /api/checks     each check with the cells its failing runs read
    PUT  /api/value      change a cell (an uncommitted change)
    POST /api/discard    drop the uncommitted changes
    POST /api/commit     commit them with a message
    GET  /api/log        the commits (of a branch, by ?branch=)
    GET  /api/changes    the uncommitted changes, one row per object
    GET  /api/commits/x  one commit with its changes
    GET  /api/compare    what a branch changes against main, who decided what, and whether it can merge
    POST /api/review     accept, reject or comment on changes of a branch
    POST /api/merge      land the accepted changes of a branch on main as one commit
    GET  /api/branches   the branches, the checked-out one marked, and how far each is ahead of main
    POST /api/branches   make a branch from the checked-out one and check it out
    POST /api/checkout   check out another branch (refused while changes are pending)
    DELETE /api/branches delete a branch (?name=)

With a persistent store of models (``--store``) the studio opens one of them, read-only, and reads it by query:

    GET  /api/models       the models in the store, and which is open
    POST /api/models/open  open another: {name}
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import tracemodel as tm

from . import sample
from .query import Settings
from .service import Studio
from .storestudio import StoreStudio

READ_ONLY = "This model is opened from a store, and it is read-only here."

STATIC = Path(__file__).parent / "static"


class ValueIn(BaseModel):
    item: str
    coords: dict[str, str]
    value: float | int | str | None = None
    nil: bool = False  # entered as nil: the source shows nothing


class CommitIn(BaseModel):
    message: str


class BranchIn(BaseModel):
    name: str


class ReviewIn(BaseModel):
    branch: str
    action: str                   # accept, reject or comment
    scopes: list[str]             # change targets from /api/compare, or "*" for everything
    note: str = ""


class MergeIn(BaseModel):
    branch: str
    message: str = ""


class ItemsIn(BaseModel):
    items: list[str] = []


class ModelIn(BaseModel):
    name: str


class QueryIn(BaseModel):
    measures: list[str] = []
    rows: list[str] = []
    columns: list[str] = []
    where: dict[str, list[str]] = {}
    how: str = "sum"


class SavedQueryIn(BaseModel):
    title: str
    query: QueryIn
    id: str | None = None   # the saved view to replace; a new one when left out


class MemberIn(BaseModel):
    dim: str
    code: str
    description: str = ""
    values: dict[str, str] = {}   # items of this dimension alone to give the new label, e.g. a pointer to its parent


class ItemIn(BaseModel):
    name: str
    dims: list[str]
    dtype: str = "float"          # float, int, str, date or ref
    ref: str | None = None        # the dimension a pointer points at
    unit: str = ""
    description: str = ""
    formula: str = ""             # "lambda revenue, cost: revenue - cost" for a calculated item


class ItemPatch(BaseModel):
    description: str | None = None
    unit: str | None = None
    formula: str | None = None    # "" removes the formula; leave it out to keep it


def sample_studio(author: str = "you") -> Studio:
    """The studio over the sample model, worked on by `author`."""
    repo = sample.build().as_author(author)
    sample.proposal(repo)
    return Studio(repo, sample.TITLE, sample.VIEWS)


def open_store_studio(store: Any, name: str, author: str = "you") -> Studio:
    """The studio over model `name` of a store (a `tracemodel.store.Store`): the model is not loaded, only its definition; a page of
    cells, a cell's detail and the failing checks are queries on the store. It is read-only, so the studio refuses every change."""
    title = next((m["title"] for m in store.models() if m["name"] == name), name)
    path = getattr(store, "path", None)   # saved queries sit beside the store, in a file of the studio's own
    settings = Settings(Path(path).with_name(Path(path).name + ".studio.json"), name) if path else None
    return StoreStudio(store, name, author, title, settings)


class Open:
    """The studio the app is serving now; it can be swapped for another model. Everything else asks it, not a fixed one."""

    def __init__(self, studio: Studio):
        self.studio = studio

    def __getattr__(self, name: str) -> Any:
        return getattr(self.studio, name)


SETTINGS = "studio.json"   # beside the repo's log: {"title": ..., "views": [...]}; the studio's own, not the model's


def open_studio(path: str | Path, author: str = "you") -> Studio:
    """The studio over the repo in directory `path` (made if it doesn't exist), worked on by `author`.

    Its title and saved views come from `studio.json` in that directory; without one the title is
    the directory's name and there are no views.
    """
    path = Path(path)
    repo = tm.Repo.open(path, author)
    settings = path / SETTINGS
    try:
        data = json.loads(settings.read_text()) if settings.exists() else {}
    except json.JSONDecodeError as e:
        raise ValueError(f"{settings} is not valid JSON: {e}") from None
    views = data.get("views", []) if isinstance(data, dict) else None
    if not isinstance(views, list) or not all(isinstance(v, dict) and {"id", "title", "items"} <= v.keys() for v in views):
        raise ValueError(f"{settings} should be {{\"title\": ..., \"views\": [{{\"id\", \"title\", \"items\", \"preset\"}}, ...]}}")
    studio = Studio(repo, data.get("title") or path.resolve().name, views)
    studio.keep_queries_in(Settings(settings))
    return studio


def create_app(studio: Studio | None = None, store: Any = None, author: str = "you") -> FastAPI:
    """The app over `studio` (the sample model by default). With a store, the models in it can be opened one at a time,
    and each is read-only."""
    studio = Open(studio or sample_studio())
    models_lock = threading.Lock()
    app = FastAPI(title="tracemodel studio")

    @app.middleware("http")
    async def read_only_models(request: Request, call_next: Any) -> Response:
        """A model opened from a store takes no change: a write is refused before it reaches the model."""
        if (studio.read_only and request.method not in ("GET", "HEAD", "OPTIONS")
                and not request.url.path.startswith(("/api/models", "/api/cells/items", "/api/query", "/api/queries"))):   # these only read, or keep the studio's own views
            return JSONResponse({"detail": READ_ONLY}, status_code=405)
        return await call_next(request)

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next: Any) -> Response:
        """A write from a page on another origin is refused: a no-cors POST needs no preflight, so a web page the
        user has open could otherwise change the model."""
        origin = request.headers.get("origin")
        if request.method not in ("GET", "HEAD", "OPTIONS") and origin and urlparse(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "cross-origin writes are not allowed"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(tm.TraceModelError)
    async def model_error(_request: Any, e: tm.TraceModelError) -> JSONResponse:
        return JSONResponse({"detail": str(e)}, status_code=422)

    @app.get("/api/models")
    def models() -> dict[str, Any]:
        return {"models": store.models() if store else [], "current": getattr(studio.studio, "model_name", None)}

    @app.post("/api/models/open")
    def open_model(body: ModelIn) -> dict[str, Any]:
        if store is None:
            raise HTTPException(404, "no store: start the studio with --store FILE")
        from tracemodel.store import UnknownModel

        with models_lock:
            try:
                studio.studio = open_store_studio(store, body.name, author)
            except UnknownModel:
                raise HTTPException(404, f"no model {body.name!r} in the store") from None
        return {"ok": True, "title": studio.title}

    @app.get("/api/model")
    def model() -> dict[str, Any]:
        return studio.definition()

    @app.get("/api/cells")
    def cells() -> dict[str, Any]:
        return studio.cells()

    @app.post("/api/cells/items")
    def cells_of(body: ItemsIn) -> dict[str, Any]:
        return studio.cells(body.items)

    @app.post("/api/query")
    def run_query(body: QueryIn) -> dict[str, Any]:
        return studio.run_query(body.model_dump())

    @app.get("/api/queries")
    def queries() -> list[dict[str, Any]]:
        return studio.queries

    @app.post("/api/queries")
    def save_query(body: SavedQueryIn) -> dict[str, Any]:
        return studio.save_query(body.title, body.query.model_dump(), body.id)

    @app.delete("/api/queries/{query_id}")
    def delete_query(query_id: str) -> dict[str, bool]:
        studio.delete_query(query_id)
        return {"ok": True}

    @app.get("/api/cell")
    def cell(item: str, coords: str = Query(description="JSON object: dimension to label")) -> dict[str, Any]:
        try:
            return studio.cell(item, json.loads(coords))
        except (json.JSONDecodeError, KeyError, TypeError, AttributeError, tm.UnknownItem, tm.UnknownCoord) as e:
            raise HTTPException(404, f"no such cell: {e}") from None

    @app.get("/api/checks")
    def checks() -> list[dict[str, Any]]:
        return studio.checks()

    @app.put("/api/value")
    def put_value(body: ValueIn) -> dict[str, bool]:
        studio.set_value(body.item, body.coords, body.value, body.nil)
        return {"ok": True}

    @app.post("/api/discard")
    def discard() -> dict[str, bool]:
        studio.discard()
        return {"ok": True}

    @app.post("/api/commit")
    def commit(body: CommitIn) -> dict[str, Any]:
        return studio.commit(body.message)

    @app.post("/api/members")
    def add_member(body: MemberIn) -> dict[str, bool]:
        studio.add_member(body.dim, body.code, body.description, body.values)
        return {"ok": True}

    @app.delete("/api/members")
    def remove_member(dim: str, code: str) -> dict[str, bool]:
        studio.remove_member(dim, code)
        return {"ok": True}

    @app.get("/api/impact/member")
    def member_impact(dim: str, code: str) -> dict[str, Any]:
        return studio.member_impact(dim, code)

    @app.post("/api/items")
    def add_item(body: ItemIn) -> dict[str, bool]:
        studio.add_item(body.model_dump())
        return {"ok": True}

    @app.patch("/api/items/{name}")
    def patch_item(name: str, body: ItemPatch) -> dict[str, bool]:
        studio.update_item(name, body.description, body.unit, body.formula, "formula" in body.model_fields_set)
        return {"ok": True}

    @app.delete("/api/items/{name}")
    def remove_item(name: str) -> dict[str, bool]:
        studio.remove_item(name)
        return {"ok": True}

    @app.get("/api/impact/item")
    def item_impact(name: str) -> dict[str, Any]:
        return studio.item_impact(name)

    @app.get("/api/log")
    def log(branch: str | None = None) -> list[dict[str, Any]]:
        return studio.log(branch)

    @app.get("/api/changes")
    def changes() -> dict[str, Any]:
        return studio.changes()

    @app.get("/api/commits/{commit}")
    def commit_detail(commit: str) -> dict[str, Any]:
        try:
            return studio.commit_detail(commit)
        except tm.LogError:
            raise HTTPException(404, f"no commit {commit}") from None

    @app.get("/api/compare")
    def compare(branch: str, onto: str = "main") -> dict[str, Any]:
        return studio.compare(branch, onto)

    @app.post("/api/review")
    def review(body: ReviewIn) -> dict[str, bool]:
        studio.rule(body.branch, body.action, body.scopes, body.note)
        return {"ok": True}

    @app.post("/api/merge")
    def merge(body: MergeIn) -> dict[str, Any]:
        return studio.merge(body.branch, body.message)

    @app.get("/api/branches")
    def branches() -> list[dict[str, Any]]:
        return studio.branches()

    @app.post("/api/branches")
    def create_branch(body: BranchIn) -> dict[str, bool]:
        studio.create_branch(body.name)
        return {"ok": True}

    @app.post("/api/checkout")
    def checkout(body: BranchIn) -> dict[str, bool]:
        studio.checkout(body.name)
        return {"ok": True}

    @app.delete("/api/branches")
    def delete_branch(name: str) -> dict[str, bool]:
        studio.delete_branch(name)
        return {"ok": True}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
