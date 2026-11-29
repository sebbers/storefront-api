"""Public catalog: what the storefront shows to everyone. Only active products appear."""

import importlib
import pkgutil
from collections.abc import Iterable
from enum import Enum
from typing import Annotated, Any

from fastapi import APIRouter, Query

from app.deps import DB
from app.schemas.catalog import CategoryOut, ProductDetail, ProductSummary
from app.schemas.common import ErrorResponse, Page
from app.services import catalog as service

# No router-level prefix or tags: the admin router may be included below, and router-level
# tags would leak onto its routes.
router = APIRouter()
TAGS: list[str | Enum] = ["catalog"]

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ErrorResponse}}


@router.get("/catalog/categories", operation_id="listCategories", response_model=list[CategoryOut], tags=TAGS)
def list_categories(db: DB) -> list[CategoryOut]:
    """Every category, by position, with how many active products it holds."""
    return service.list_public_categories(db)


@router.get(
    "/catalog/products",
    tags=TAGS,
    operation_id="listProducts",
    response_model=Page[ProductSummary],
    responses={**NOT_FOUND, 400: {"model": ErrorResponse}},
)
def list_products(
    db: DB,
    category: Annotated[str | None, Query(description="Category slug")] = None,
    q: Annotated[str | None, Query(description="Search product names (fuzzy)", max_length=200)] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[ProductSummary]:
    """Active products with their active prices and first image. Sorted by name, or by
    relevance when searching. Keyset pagination: pass `next_cursor` back as `after`."""
    return service.list_public_products(db, category=category, q=q, after=after, limit=limit)


@router.get(
    "/catalog/products/{slug}",
    tags=TAGS,
    operation_id="getProduct",
    response_model=ProductDetail,
    responses=NOT_FOUND,
)
def get_product(slug: str, db: DB) -> ProductDetail:
    """Product detail. Draft and archived products are 404."""
    return service.get_public_product(db, slug)


def discovery_finds_admin_package(api_path: Iterable[str]) -> bool:
    """Would router discovery (pkgutil.walk_packages over app.api) descend into app.api.admin?

    Asks the same import machinery discovery uses instead of looking for a file on disk, so the
    answer stays right if the app runs from a wheel or zip. pkgutil lists only regular packages
    (with an __init__.py); a bare directory is a namespace package that discovery skips."""
    return any(info.name == "admin" and info.ispkg for info in pkgutil.iter_modules(list(api_path)))


# Temporary: app/api/admin/ has no __init__.py on main, so discovery skips it and the admin
# products router is mounted from here. Once the foundation adds that file, discovery mounts the
# router itself and this turns off, so it is never mounted twice. Remove this block in the same
# merge that adds the file (tests/api/test_admin_products_api.py guards against double mounts).
if not discovery_finds_admin_package(importlib.import_module("app.api").__path__):
    from app.api.admin.products import router as _admin_products_router

    router.include_router(_admin_products_router)
