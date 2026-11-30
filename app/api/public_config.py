"""GET /config/public: what the frontend needs to know before anyone signs in (which payment
provider to load, the Stripe publishable key, the product name, whether "Sign in with GitHub"
is on). Nothing secret: the publishable key is meant for browsers."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.config import Settings, get_settings

router = APIRouter(prefix="/config", tags=["config"])

APP_NAME = "Tillset"


class PublicConfigOut(BaseModel):
    payment_provider: Literal["fake", "stripe"] = Field(
        description='"fake": no Stripe.js; complete payments with the /dev/fake-payments endpoints'
    )
    stripe_publishable_key: str | None = Field(description="Set when payment_provider is stripe")
    app_name: str = Field(examples=[APP_NAME])
    github_oauth_enabled: bool


def public_config(settings: Settings) -> PublicConfigOut:
    stripe = settings.payment_provider == "stripe"
    return PublicConfigOut(
        payment_provider=settings.payment_provider,
        stripe_publishable_key=(settings.stripe_publishable_key or None) if stripe else None,
        app_name=APP_NAME,
        github_oauth_enabled=bool(settings.github_client_id and settings.github_client_secret),
    )


@router.get("/public", operation_id="getPublicConfig", response_model=PublicConfigOut)
def get_public_config() -> PublicConfigOut:
    """Public, cacheable, no login."""
    return public_config(get_settings())
