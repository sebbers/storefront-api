"""The GraphQL schema: types, the Query root, and the guards that bound what one request costs.

Bounds, so a single document can't ask for the whole database:
- page size: `first` is 1..MAX_PAGE_SIZE (50) on every list that pages,
- depth: QueryDepthLimiter (the schema has no cycles today; the limit keeps it that way),
- aliases: MaxAliasesLimiter, so `a: products(first: 50) b: products(first: 50) ...` can't
  multiply one page into hundreds,
- size: MaxTokensLimiter on the document itself.

Field names are camelCase (strawberry's default). Money is `*Cents: Int` plus `currency`, as in
REST. Ids are `ID` (strings): database ids are bigint and GraphQL Int is 32-bit.
"""

from datetime import datetime
from enum import Enum

import strawberry
from strawberry.extensions import MaxAliasesLimiter, MaxTokensLimiter, QueryDepthLimiter

from app.errors import AppError, NotFound
from app.graphql import repository as gql_repo
from app.graphql.context import GraphQLContext
from app.pagination import decode_cursor, encode_cursor
from app.repositories import catalog as catalog_repo
from app.services import catalog as catalog_service
from app.services import checkout as checkout_service

MAX_PAGE_SIZE = 50
DEFAULT_PAGE_SIZE = 20
MAX_DEPTH = 8
MAX_ALIASES = 15
MAX_TOKENS = 2000

Info = strawberry.Info[GraphQLContext, None]


def page_size(first: int | None) -> int:
    n = DEFAULT_PAGE_SIZE if first is None else first
    if not 1 <= n <= MAX_PAGE_SIZE:
        raise AppError("invalid_page_size", f"first must be between 1 and {MAX_PAGE_SIZE}", field="first")
    return n


def _invalid_cursor() -> AppError:
    return AppError("invalid_cursor", "The pagination cursor is invalid", field="after")


# ---------------------------------------------------------------- catalog types


@strawberry.enum
class PriceKind(Enum):
    ONE_TIME = "one_time"
    RECURRING = "recurring"


@strawberry.enum
class PriceInterval(Enum):
    MONTH = "month"
    YEAR = "year"


@strawberry.type
class Price:
    id: strawberry.ID
    amount_cents: int
    currency: str
    kind: PriceKind
    interval: PriceInterval | None
    interval_count: int
    trial_days: int

    @staticmethod
    def of(p: catalog_repo.PriceRow) -> "Price":
        return Price(
            id=strawberry.ID(str(p.id)),
            amount_cents=p.amount_cents,
            currency=p.currency.strip(),
            kind=PriceKind(p.kind),
            interval=PriceInterval(p.interval) if p.interval else None,
            interval_count=p.interval_count,
            trial_days=p.trial_days,
        )


@strawberry.type
class Image:
    id: strawberry.ID
    url: str
    alt: str
    position: int


@strawberry.type
class CategoryRef:
    id: strawberry.ID
    slug: str
    name: str


@strawberry.type
class Category:
    id: strawberry.ID
    slug: str
    name: str
    position: int
    product_count: int = strawberry.field(description="Active products in this category")


@strawberry.type
class Product:
    id: strawberry.ID
    slug: str
    name: str
    description: str = strawberry.field(description="Markdown")
    category: CategoryRef | None
    delivers_license_key: bool
    has_download: bool
    _pk: strawberry.Private[int]

    @strawberry.field(description="Active prices: one-time first, then monthly, then yearly, cheapest first")
    async def prices(self, info: Info) -> list[Price]:
        return [Price.of(p) for p in await info.context.loaders.prices.load(self._pk)]

    @strawberry.field(description="Images by position")
    async def images(self, info: Info) -> list[Image]:
        rows = await info.context.loaders.images.load(self._pk)
        return [Image(id=strawberry.ID(str(i.id)), url=i.url, alt=i.alt, position=i.position) for i in rows]

    @staticmethod
    def of(p: catalog_repo.ProductRow) -> "Product":
        category = None
        if p.category_id is not None and p.category_slug is not None and p.category_name is not None:
            category = CategoryRef(id=strawberry.ID(str(p.category_id)), slug=p.category_slug, name=p.category_name)
        return Product(
            id=strawberry.ID(str(p.id)),
            slug=p.slug,
            name=p.name,
            description=p.description,
            category=category,
            delivers_license_key=p.delivers_license_key,
            has_download=p.download_url is not None,
            _pk=p.id,
        )


@strawberry.type
class PageInfo:
    end_cursor: str | None = strawberry.field(description="Pass as `after` for the next page")
    has_next_page: bool


@strawberry.type
class ProductConnection:
    nodes: list[Product]
    page_info: PageInfo


# ---------------------------------------------------------------- account types


@strawberry.enum
class OrderStatus(Enum):
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    CANCELED = "canceled"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"


@strawberry.type
class OrderItem:
    id: strawberry.ID
    product_id: strawberry.ID
    product_name: str = strawberry.field(description="As it was when ordered")
    price_kind: str
    unit_amount_cents: int
    quantity: int
    discount_cents: int
    tax_cents: int
    line_total_cents: int


@strawberry.type
class Order:
    number: str
    status: OrderStatus
    total_cents: int
    currency: str
    item_count: int
    created_at: datetime
    paid_at: datetime | None
    _pk: strawberry.Private[int]

    @strawberry.field
    async def items(self, info: Info) -> list[OrderItem]:
        rows = await info.context.loaders.order_items.load(self._pk)
        return [
            OrderItem(
                id=strawberry.ID(str(i.id)),
                product_id=strawberry.ID(str(i.product_id)),
                product_name=i.product_name,
                price_kind=i.price_kind,
                unit_amount_cents=i.unit_amount_cents,
                quantity=i.quantity,
                discount_cents=i.discount_cents,
                tax_cents=i.tax_cents,
                line_total_cents=i.line_total_cents,
            )
            for i in rows
        ]


@strawberry.type
class OrderConnection:
    nodes: list[Order]
    page_info: PageInfo


@strawberry.enum
class SubscriptionStatus(Enum):
    INCOMPLETE = "incomplete"
    TRIALING = "trialing"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    CANCELED = "canceled"


@strawberry.type
class Subscription:
    id: strawberry.ID
    status: SubscriptionStatus
    product_id: strawberry.ID
    product_name: str
    quantity: int
    amount_cents: int = strawberry.field(description="Price per interval, per unit")
    currency: str
    interval: PriceInterval
    interval_count: int
    current_period_start: datetime
    current_period_end: datetime
    cancel_at_period_end: bool
    canceled_at: datetime | None
    ended_at: datetime | None

    @staticmethod
    def of(s: gql_repo.SubscriptionRow) -> "Subscription":
        return Subscription(
            id=strawberry.ID(str(s.id)),
            status=SubscriptionStatus(s.status),
            product_id=strawberry.ID(str(s.product_id)),
            product_name=s.product_name,
            quantity=s.quantity,
            amount_cents=s.amount_cents,
            currency=s.currency,
            interval=PriceInterval(s.interval),
            interval_count=s.interval_count,
            current_period_start=s.current_period_start,
            current_period_end=s.current_period_end,
            cancel_at_period_end=s.cancel_at_period_end,
            canceled_at=s.canceled_at,
            ended_at=s.ended_at,
        )


def _order_cursor(after: str | None) -> tuple[datetime, int] | None:
    values = decode_cursor(after)
    if values is None:
        return None
    try:
        created_at, order_id = values
        return datetime.fromisoformat(created_at), int(order_id)
    except (ValueError, TypeError) as exc:
        raise _invalid_cursor() from exc


@strawberry.type
class Me:
    email: str
    name: str
    _user_id: strawberry.Private[int]

    @strawberry.field(description="Newest first. Same cursors as GET /api/v1/account/orders.")
    def orders(self, info: Info, first: int | None = DEFAULT_PAGE_SIZE, after: str | None = None) -> OrderConnection:
        n = page_size(first)
        rows = checkout_service.list_orders(
            info.context.session, self._user_id, limit=n + 1, after=_order_cursor(after)
        )
        page = rows[:n]
        more = len(rows) > n
        return OrderConnection(
            nodes=[
                Order(
                    number=o.number,
                    status=OrderStatus(o.status),
                    total_cents=o.total_cents,
                    currency=o.currency.strip(),
                    item_count=o.item_count,
                    created_at=o.created_at,
                    paid_at=o.paid_at,
                    _pk=o.id,
                )
                for o in page
            ],
            page_info=PageInfo(
                end_cursor=encode_cursor(page[-1].created_at.isoformat(), page[-1].id) if more else None,
                has_next_page=more,
            ),
        )

    @strawberry.field(description="Live subscriptions first, then past ones, newest first")
    def subscriptions(self, info: Info) -> list[Subscription]:
        return [Subscription.of(s) for s in gql_repo.subscriptions_for_user(info.context.session, self._user_id)]


# ---------------------------------------------------------------- Query

# Cursor value types per catalog sort, as GET /api/v1/catalog/products encodes them, so a
# cursor from either API works in the other.
_PRODUCT_CURSOR_TYPES: dict[str, tuple[type, ...]] = {"name": (str, int), "rank": (int, int)}


def _product_cursor(after: str | None, sort: str) -> list[object] | None:
    values = decode_cursor(after)
    if values is None:
        return None
    types = _PRODUCT_CURSOR_TYPES[sort]
    if len(values) != len(types) or not all(
        isinstance(v, t) and not isinstance(v, bool) for v, t in zip(values, types, strict=True)
    ):
        raise _invalid_cursor()
    return values


@strawberry.type
class Query:
    @strawberry.field(description="Every category, by position, with its active product count")
    def categories(self, info: Info) -> list[Category]:
        return [
            Category(
                id=strawberry.ID(str(c.id)),
                slug=c.slug,
                name=c.name,
                position=c.position,
                product_count=c.product_count,
            )
            for c in catalog_service.list_public_categories(info.context.session)
        ]

    @strawberry.field(description="Active products, by name, or by relevance when searching")
    def products(
        self,
        info: Info,
        category: str | None = None,
        search: str | None = None,
        first: int | None = DEFAULT_PAGE_SIZE,
        after: str | None = None,
    ) -> ProductConnection:
        session = info.context.session
        n = page_size(first)
        q = catalog_service.normalize_query(search)
        if category is not None and not catalog_repo.category_exists(session, slug=category):
            raise NotFound("category")
        sort = "rank" if q else "name"
        rows = catalog_repo.search_products(
            session,
            statuses=["active"],
            category_slug=category,
            q=q,
            sort="name",
            cursor=_product_cursor(after, sort),
            limit=n + 1,
        )
        page = rows[:n]
        more = len(rows) > n
        end_cursor = (
            encode_cursor(*catalog_repo.cursor_values(page[-1], sort="name", searching=q is not None)) if more else None
        )
        return ProductConnection(
            nodes=[Product.of(p) for p in page], page_info=PageInfo(end_cursor=end_cursor, has_next_page=more)
        )

    @strawberry.field(description="One active product by slug; null if missing, draft or archived")
    def product(self, info: Info, slug: str) -> Product | None:
        p = catalog_repo.get_product_by_slug(info.context.session, slug)
        if p is None or p.status != "active":
            return None
        return Product.of(p)

    @strawberry.field(description="The signed-in customer (session cookie); null when signed out")
    def me(self, info: Info) -> Me | None:
        user = info.context.user()
        if user is None:
            return None
        return Me(email=user.email, name=user.name, _user_id=user.id)


def build_schema(*, max_depth: int = MAX_DEPTH, max_aliases: int = MAX_ALIASES) -> strawberry.Schema:
    return strawberry.Schema(
        query=Query,
        extensions=[
            lambda: QueryDepthLimiter(max_depth=max_depth),
            lambda: MaxAliasesLimiter(max_alias_count=max_aliases),
            lambda: MaxTokensLimiter(max_token_count=MAX_TOKENS),
        ],
    )


schema = build_schema()
