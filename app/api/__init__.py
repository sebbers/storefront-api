"""Router registration by discovery: any module under app.api with a `router` is mounted
under /api/v1. Add a file; don't edit this one."""

from fastapi import APIRouter, FastAPI

from app.plugins import import_submodules


def register_routers(app: FastAPI) -> None:
    api = APIRouter(prefix="/api/v1")
    for module in sorted(import_submodules("app.api"), key=lambda m: m.__name__):
        router = getattr(module, "router", None)
        if isinstance(router, APIRouter):
            api.include_router(router)
    app.include_router(api)
