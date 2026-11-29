"""Per-request GraphQL context: the request's DB session, the clock, the signed-in customer
(resolved lazily, from the session cookie, only if a resolver asks), and fresh DataLoaders.

Loaders are per request on purpose: their cache must never serve one customer's rows to
another, and must not outlive the transaction that read them.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field

from fastapi import Request
from sqlalchemy.orm import Session
from strawberry.dataloader import DataLoader

from app.auth.sessions import SESSION_COOKIE, CurrentUser, load_user
from app.clock import Clock
from app.graphql import repository as gql_repo
from app.repositories import catalog as catalog_repo


@dataclass
class Loaders:
    session: Session
    prices: DataLoader[int, list[catalog_repo.PriceRow]] = field(init=False)
    images: DataLoader[int, list[catalog_repo.ImageRow]] = field(init=False)
    order_items: DataLoader[int, list[gql_repo.ItemRow]] = field(init=False)

    def __post_init__(self) -> None:
        s = self.session

        async def prices(ids: Sequence[int]) -> list[list[catalog_repo.PriceRow]]:
            grouped = catalog_repo.prices_for(s, list(ids), active_only=True)
            return [grouped.get(i, []) for i in ids]

        async def images(ids: Sequence[int]) -> list[list[catalog_repo.ImageRow]]:
            grouped = catalog_repo.images_for(s, list(ids))
            return [grouped.get(i, []) for i in ids]

        async def order_items(ids: Sequence[int]) -> list[list[gql_repo.ItemRow]]:
            grouped = gql_repo.items_for_orders(s, list(ids))
            return [grouped.get(i, []) for i in ids]

        self.prices = DataLoader(load_fn=prices)
        self.images = DataLoader(load_fn=images)
        self.order_items = DataLoader(load_fn=order_items)


class GraphQLContext:
    def __init__(
        self, *, session: Session, clock: Clock, request: Request | None = None, session_token: str | None = None
    ):
        self.session = session
        self.clock = clock
        self.request = request
        self._token = (
            session_token if session_token is not None else (request.cookies.get(SESSION_COOKIE) if request else None)
        )
        self._user: CurrentUser | None = None
        self._user_loaded = False
        self.loaders = Loaders(session)

    def user(self) -> CurrentUser | None:
        """The customer behind the session cookie, or None. Looked up once per request."""
        if not self._user_loaded:
            self._user = load_user(self.session, self._token, now=self.clock.now()) if self._token else None
            self._user_loaded = True
        return self._user
