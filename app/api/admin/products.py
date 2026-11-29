"""Admin product editor: products, prices, images, categories, license key pools.

Every route requires an admin (router-level dependency, so no route can forget it), and every
change writes an audit row in the service, in the same transaction.
"""

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import TypeAdapter, ValidationError

from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.errors import AppError
from app.schemas.catalog import (
    AdminCategoryOut,
    AdminPriceOut,
    AdminProductOut,
    AdminProductSummary,
    CategoryCreate,
    CategoryUpdate,
    ImageCreate,
    ImageOut,
    LicenseKeyLoadResult,
    LicenseKeysIn,
    LicenseKeyStats,
    PriceCreate,
    ProductCreate,
    ProductStatus,
    ProductUpdate,
)
from app.schemas.common import ErrorResponse, Page
from app.services import catalog as service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {**NOT_FOUND, 409: {"model": ErrorResponse}}

MAX_KEYS_BODY_BYTES = 2_000_000

# ---------------------------------------------------------------- products


@router.get("/products", operation_id="listAdminProducts", response_model=Page[AdminProductSummary], responses=ERRORS)
def list_products(
    db: DB,
    q: Annotated[str | None, Query(description="Search product names (fuzzy)", max_length=200)] = None,
    status: Annotated[ProductStatus | None, Query()] = None,
    category: Annotated[str | None, Query(description="Category slug")] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AdminProductSummary]:
    """Every product in any status, newest first (by relevance when searching)."""
    return service.list_admin_products(db, q=q, status=status, category=category, after=after, limit=limit)


@router.get(
    "/products/{product_id}", operation_id="getAdminProduct", response_model=AdminProductOut, responses=NOT_FOUND
)
def get_product(product_id: int, db: DB) -> AdminProductOut:
    """A product with every price (active and inactive) and its images."""
    return service.get_admin_product(db, product_id)


@router.post(
    "/products",
    operation_id="createProduct",
    response_model=AdminProductOut,
    status_code=status.HTTP_201_CREATED,
    responses={**CONFLICT, 422: {"model": ErrorResponse}},
)
def create_product(body: ProductCreate, db: DB, user: Admin, clock: ClockDep) -> AdminProductOut:
    """New product (draft by default). 409 `slug_taken` if the slug is in use."""
    return service.create_product(db, body, actor_id=actor_id(user), now=clock.now())


@router.patch(
    "/products/{product_id}",
    operation_id="updateProduct",
    response_model=AdminProductOut,
    responses={**CONFLICT, 422: {"model": ErrorResponse}},
)
def update_product(product_id: int, body: ProductUpdate, db: DB, user: Admin, clock: ClockDep) -> AdminProductOut:
    """Change any of name, slug, description, status, category, delivers_license_key, download_url."""
    return service.update_product(db, product_id, body, actor_id=actor_id(user), now=clock.now())


# ---------------------------------------------------------------- prices


@router.post(
    "/products/{product_id}/prices",
    operation_id="createPrice",
    response_model=AdminPriceOut,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, 422: {"model": ErrorResponse}},
)
def create_price(product_id: int, body: PriceCreate, db: DB, user: Admin, clock: ClockDep) -> AdminPriceOut:
    """Add a price. Prices are immutable, so there is no update: to change a price, add the new
    one and deactivate the old one. Existing orders and subscriptions keep the old price."""
    return service.add_price(db, product_id, body, actor_id=actor_id(user), now=clock.now())


@router.post(
    "/prices/{price_id}/deactivate", operation_id="deactivatePrice", response_model=AdminPriceOut, responses=NOT_FOUND
)
def deactivate_price(price_id: int, db: DB, user: Admin, clock: ClockDep) -> AdminPriceOut:
    """Stop offering a price. Idempotent."""
    return service.deactivate_price(db, price_id, actor_id=actor_id(user), now=clock.now())


# ---------------------------------------------------------------- images


@router.post(
    "/products/{product_id}/images",
    operation_id="addProductImage",
    response_model=ImageOut,
    status_code=status.HTTP_201_CREATED,
    responses={**CONFLICT, 422: {"model": ErrorResponse}},
)
def add_image(product_id: int, body: ImageCreate, db: DB, user: Admin, clock: ClockDep) -> ImageOut:
    """Attach an image by URL (no file storage). 409 `image_position_taken` on a used position."""
    return service.add_image(db, product_id, body, actor_id=actor_id(user), now=clock.now())


@router.delete(
    "/products/{product_id}/images/{image_id}",
    operation_id="deleteProductImage",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=NOT_FOUND,
)
def delete_image(product_id: int, image_id: int, db: DB, user: Admin, clock: ClockDep) -> None:
    service.remove_image(db, product_id, image_id, actor_id=actor_id(user), now=clock.now())


# ---------------------------------------------------------------- categories


@router.get("/categories", operation_id="listAdminCategories", response_model=list[AdminCategoryOut], responses=ERRORS)
def list_categories(db: DB) -> list[AdminCategoryOut]:
    """Every category with its product count across all statuses."""
    return service.list_admin_categories(db)


@router.post(
    "/categories",
    operation_id="createCategory",
    response_model=AdminCategoryOut,
    status_code=status.HTTP_201_CREATED,
    responses={**CONFLICT, 422: {"model": ErrorResponse}},
)
def create_category(body: CategoryCreate, db: DB, user: Admin) -> AdminCategoryOut:
    return service.create_category(db, body, actor_id=actor_id(user))


@router.patch(
    "/categories/{category_id}",
    operation_id="updateCategory",
    response_model=AdminCategoryOut,
    responses={**CONFLICT, 422: {"model": ErrorResponse}},
)
def update_category(category_id: int, body: CategoryUpdate, db: DB, user: Admin) -> AdminCategoryOut:
    return service.update_category(db, category_id, body, actor_id=actor_id(user))


@router.delete(
    "/categories/{category_id}",
    operation_id="deleteCategory",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=NOT_FOUND,
)
def delete_category(category_id: int, db: DB, user: Admin) -> None:
    """Delete a category. Its products stay, uncategorised."""
    service.delete_category(db, category_id, actor_id=actor_id(user))


# ---------------------------------------------------------------- license keys

_KEYS_JSON = TypeAdapter(LicenseKeysIn | list[str])


async def _raw_body(request: Request) -> tuple[str, bytes]:
    """The handler stays sync; reading the body is the one await, so it lives in a dependency."""
    body = await request.body()
    if len(body) > MAX_KEYS_BODY_BYTES:
        raise AppError("body_too_large", "Upload at most 2 MB of keys at a time", status=413)
    return request.headers.get("content-type", "").split(";")[0].strip().lower(), body


def _parse_keys(content_type: str, body: bytes) -> list[str]:
    try:
        text_body = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AppError("invalid_request", "The body must be UTF-8", status=422) from exc
    if content_type in ("text/csv", "text/plain"):
        return service.parse_license_keys_csv(text_body)
    if content_type == "application/json":
        try:
            parsed = _KEYS_JSON.validate_python(json.loads(text_body))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise AppError(
                "invalid_request", 'Send {"keys": ["..."]} or a JSON list of strings', field="keys", status=422
            ) from exc
        return parsed.keys if isinstance(parsed, LicenseKeysIn) else parsed
    raise AppError("unsupported_media_type", "Send application/json or text/csv", status=415)


@router.post(
    "/products/{product_id}/license-keys",
    operation_id="loadLicenseKeys",
    response_model=LicenseKeyLoadResult,
    responses={
        **CONFLICT,
        413: {"model": ErrorResponse},
        415: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "anyOf": [
                            LicenseKeysIn.model_json_schema(),
                            {"type": "array", "items": {"type": "string"}},
                        ]
                    }
                },
                "text/csv": {"schema": {"type": "string", "description": "One key per row, first column"}},
            },
        }
    },
)
def load_license_keys(
    product_id: int,
    db: DB,
    user: Admin,
    raw: Annotated[tuple[str, bytes], Depends(_raw_body)],
) -> LicenseKeyLoadResult:
    """Bulk load keys into the product's pool, as JSON or CSV (first column, optional "key"
    header). Duplicates are skipped and counted; existing keys are never touched."""
    keys = _parse_keys(*raw)
    return service.load_license_keys(db, product_id, keys, actor_id=actor_id(user))


@router.get(
    "/products/{product_id}/license-keys/stats",
    operation_id="getLicenseKeyStats",
    response_model=LicenseKeyStats,
    responses=NOT_FOUND,
)
def license_key_stats(product_id: int, db: DB) -> LicenseKeyStats:
    """How many keys are free, assigned and revoked."""
    return service.license_key_stats(db, product_id)
