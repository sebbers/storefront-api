"""Provider selection. Tests override `get_provider` with a FakeProvider they can inspect."""

from functools import lru_cache
from typing import Annotated

from fastapi import Depends

from app.config import get_settings
from app.payments.fake import FakeProvider
from app.payments.provider import PaymentProvider


@lru_cache
def get_provider() -> PaymentProvider:
    settings = get_settings()
    if settings.payment_provider == "stripe":
        from app.payments.stripe_provider import StripeProvider  # type: ignore[import-not-found,unused-ignore]

        return StripeProvider(settings.stripe_secret_key, settings.stripe_webhook_secret)  # type: ignore[no-any-return,unused-ignore]
    return FakeProvider(webhook_secret=settings.fake_webhook_secret)


ProviderDep = Annotated[PaymentProvider, Depends(get_provider)]
