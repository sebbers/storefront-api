"""HTTP binding for the GraphQL schema: POST /graphql (queries), GET /graphql (GraphiQL, not in prod).

Why not strawberry's GraphQLRouter: it executes on the event loop, and our resolvers use the
sync SQLAlchemy session, so every query would block the loop for its whole duration. Like every
other route here, this handler is a sync `def` that FastAPI runs in its threadpool; inside it,
the async executor runs on a private event loop in that thread, which is what lets
DataLoaders batch (they collect `load()` calls made in one tick, then run one query). The
session never crosses threads.

CSRF: this endpoint is read-only, and it only accepts `Content-Type: application/json`, which a
cross-site form can't send and a cross-site fetch can't send without a CORS preflight we never
approve. So a page on another site can't make a signed-in customer's browser run a query
whose answer it could read.

Errors follow the GraphQL spec (HTTP 200, `errors` beside `data`). An AppError raised by a
resolver keeps its code in `extensions.code` (`category_not_found`, `invalid_cursor`,
`invalid_page_size`). Anything unexpected is logged and masked as `internal_error`.
"""

import asyncio
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from graphql import GraphQLError
from pydantic import BaseModel, Field
from strawberry.http.ides import get_graphql_ide_html

from app.clock import ClockDep
from app.config import get_settings
from app.deps import DB
from app.errors import AppError, error_body
from app.graphql.context import GraphQLContext
from app.graphql.schema import schema

log = structlog.get_logger()

router = APIRouter()


class GraphQLRequest(BaseModel):
    query: str = Field(max_length=20_000)
    variables: dict[str, Any] | None = None
    operation_name: str | None = Field(default=None, alias="operationName")


class GraphQLErrorOut(BaseModel):
    message: str
    path: list[str | int] | None = None
    locations: list[dict[str, int]] | None = None
    extensions: dict[str, Any] | None = None


class GraphQLResponse(BaseModel):
    data: dict[str, Any] | None = None
    errors: list[GraphQLErrorOut] | None = None


def format_error(error: GraphQLError) -> dict[str, Any]:
    out: dict[str, Any] = dict(error.formatted)
    original = error.original_error
    if original is None:
        # A parse or validation error (bad syntax, unknown field, depth/alias limits).
        out["extensions"] = {**(out.get("extensions") or {}), "code": "invalid_query"}
    elif isinstance(original, AppError):
        out["extensions"] = {"code": original.code, "field": original.field}
    else:
        log.error("graphql.resolver_failed", path=error.path, error=repr(original), exc_info=original)
        out["message"] = "Internal server error"
        out["extensions"] = {"code": "internal_error"}
    return out


def execute(body: GraphQLRequest, context: GraphQLContext) -> dict[str, Any]:
    """Run one operation to completion on a private event loop (see the module docstring)."""
    result = asyncio.run(
        schema.execute(
            body.query,
            variable_values=body.variables,
            context_value=context,
            operation_name=body.operation_name,
        )
    )
    out: dict[str, Any] = {"data": result.data}
    if result.errors:
        out["errors"] = [format_error(e) for e in result.errors]
    return out


@router.post(
    "/graphql",
    tags=["graphql"],
    operation_id="queryGraphql",
    response_model=GraphQLResponse,
    responses={415: {"description": "Content-Type must be application/json"}},
)
def graphql(body: GraphQLRequest, request: Request, db: DB, clock: ClockDep) -> JSONResponse:
    """Read-only GraphQL endpoint (catalog, product, me). Auth: the session cookie. The schema
    is introspectable; GraphiQL is served on GET outside production."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return JSONResponse(error_body("unsupported_media_type", "Send application/json"), status_code=415)
    context = GraphQLContext(session=db, clock=clock, request=request)
    return JSONResponse(execute(body, context))


@router.get("/graphql", include_in_schema=False, response_class=HTMLResponse)
def graphiql() -> HTMLResponse:
    if get_settings().env == "prod":
        return HTMLResponse(status_code=404)
    return HTMLResponse(get_graphql_ide_html(graphql_ide="graphiql"))
