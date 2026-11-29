"""Router registration. Every API route lives under /api/v1."""

from fastapi import APIRouter, FastAPI


def register_routers(app: FastAPI) -> None:
    api = APIRouter(prefix="/api/v1")
    app.include_router(api)
