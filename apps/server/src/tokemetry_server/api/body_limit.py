"""Refuse request bodies over the size limit while they arrive.

``Content-Length`` is only a claim, and a chunked request makes none, so the
bytes are counted. This is plain ASGI because it has to sit between the server
and whatever reads the body.
"""

from __future__ import annotations

from fastapi import status
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _BodyTooLargeError(Exception):
    """Ends the reading of a body; never leaves this module as an error."""


class BodyLimitMiddleware:
    """Stops reading a request body once it exceeds ``max_bytes`` (413)."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        """Wrap ``app``."""
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Count the body of an HTTP request; pass everything else through."""
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        received = 0
        refused = False

        async def counted() -> Message:
            nonlocal received, refused
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_bytes:
                    refused = True
                    raise _BodyTooLargeError
            return message

        async def unless_refused(message: Message) -> None:
            # What reads the body turns the exception into an answer of its own.
            if not refused:
                await send(message)

        try:
            await self._app(scope, counted, unless_refused)
        except Exception:
            if not refused:
                raise
        if refused:
            response = JSONResponse(
                {"detail": "request body too large"},
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                headers={"Connection": "close"},
            )
            await response(scope, receive, send)
