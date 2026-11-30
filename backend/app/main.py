"""FastAPI application."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.requests import Request

from app.api.v1.router import router as v1_router
from app.core.config import get_settings
from app.notifications.worker import start_worker
from app.products.images import router as product_images_router

# Nginx allows 26 MB. Starlette otherwise stops each multipart part at 1 MB,
# before the 5 MB image check and the 25 MB specification-sheet check.
_MAX_UPLOAD_PART_BYTES = 26 * 1024 * 1024
_original_form = Request.form


def _form(
    self: Request,
    *,
    max_files: int | float = 1000,
    max_fields: int | float = 1000,
    max_part_size: int = _MAX_UPLOAD_PART_BYTES,
):
    return _original_form(self, max_files=max_files, max_fields=max_fields, max_part_size=max_part_size)


Request.form = _form  # type: ignore[method-assign]


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    stop = start_worker()
    try:
        yield
    finally:
        if stop is not None:
            stop.set()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Omniprod API", version="0.1.0", lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.origin_list(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-CSRF-Token"],
    )
    app.include_router(v1_router, prefix="/api/v1")
    app.include_router(product_images_router)
    return app


app = create_app()
