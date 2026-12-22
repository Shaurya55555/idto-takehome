"""Every error leaves through the standard envelope, never the framework's default error page."""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from common.envelope import envelope

log = logging.getLogger("regcheck")


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        # e.g. a required header (X-Org-Id) is missing. Field names only, never the offending values.
        fields = ", ".join(".".join(str(p) for p in e["loc"][1:]) or "request" for e in exc.errors())
        return envelope("MALFORMED_REQUEST", f"Invalid request: {fields}.", billed=False)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        return envelope("MALFORMED_REQUEST", f"{exc.status_code}: {exc.detail}", billed=False)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        # Log the exception TYPE and route only: messages and tracebacks can carry request data.
        log.error("unhandled %s on %s", type(exc).__name__, request.url.path)
        return envelope("REGISTRY_FAILURE", "Internal error. You were not charged.", billed=False)
