"""Live event WebSocket stream for the dashboard.

The first message of a client is ``{"token": "..."}``: a browser cannot send an
Authorization header with the handshake, and a token in the address would end up
in the logs of the server and of every proxy on the way. Other clients may send
the header instead. The server answers ``{"type": "ready"}`` and then sends the
JSON messages that ingest publishes (for example a summary of each accepted
event batch).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from collections.abc import Iterator

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from starlette.applications import Starlette

from tokemetry_server.config import Settings
from tokemetry_server.db import models
from tokemetry_server.scopes import QUERY_READ
from tokemetry_server.security import hash_token

router = APIRouter()

#: Seconds a new connection has to send its token.
_SIGN_IN_SECONDS = 5.0
#: Connections that may be waiting for it at a time, and their key in the counts.
_MAX_SIGNING_IN = 20
_SIGNING_IN = "signing in"


async def _authorize(app: Starlette, token: str | None) -> bool:
    """Return True if ``token`` may read the stream (bootstrap or ``query:read``).

    The stream carries the same data as the REST query surface, so it requires
    the ``query:read`` scope to match (NFR-SEC-008).
    """
    if not token or not token.isascii():
        return False
    settings: Settings = app.state.settings
    if settings.api_bootstrap_token and hmac.compare_digest(
        token.encode("utf-8"), settings.api_bootstrap_token.encode("utf-8")
    ):
        return True
    async with app.state.session_factory() as session:
        result = await session.execute(
            select(models.ApiToken).where(
                models.ApiToken.token_hash == hash_token(token),
                models.ApiToken.revoked.is_(False),
            )
        )
        row = result.scalar_one_or_none()
        return row is not None and QUERY_READ in (row.scopes or [])


def _header_token(websocket: WebSocket) -> str | None:
    """The token of the Authorization header, which browsers cannot send."""
    scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token else None


async def _first_message_token(websocket: WebSocket) -> str | None:
    """The token that an accepted connection sends first, or None."""
    try:
        async with asyncio.timeout(_SIGN_IN_SECONDS):
            message = json.loads(await websocket.receive_text())
    except (TimeoutError, ValueError, KeyError, RecursionError):
        return None
    token = message.get("token") if isinstance(message, dict) else None
    return token if isinstance(token, str) else None


@router.websocket("/api/v1/stream")
async def stream(websocket: WebSocket) -> None:
    """Stream live events to an authenticated dashboard client."""
    app = websocket.app
    connections: dict[str, int] = app.state.ws_connections
    # Anyone can open a connection; only a few may be waiting to sign in.
    if connections.get(_SIGNING_IN, 0) >= _MAX_SIGNING_IN:
        await websocket.close(code=1013)  # try again later
        return
    try:
        with _counted(connections, _SIGNING_IN):
            token = _header_token(websocket)
            waits = token is None
            if waits:
                await websocket.accept()
                token = await _first_message_token(websocket)
            if token is None or not await _authorize(app, token):
                await websocket.close(code=1008)  # policy violation
                return
        # Cap concurrent connections per token so one credential cannot exhaust
        # the server's sockets (NFR-SEC-003).
        key = hash_token(token)
        if connections.get(key, 0) >= app.state.settings.ws_max_connections_per_token:
            await websocket.close(code=1013)
            return
        with _counted(connections, key):
            if not waits:
                await websocket.accept()
            await _relay(websocket, token)
    except WebSocketDisconnect:
        return


@contextlib.contextmanager
def _counted(connections: dict[str, int], key: str) -> Iterator[None]:
    """Count a connection under ``key`` while the block runs."""
    connections[key] = connections.get(key, 0) + 1
    try:
        yield
    finally:
        connections[key] -= 1
        if connections[key] <= 0:
            connections.pop(key, None)


async def _relay(websocket: WebSocket, token: str) -> None:
    """Forward published messages until the client leaves or the token is revoked."""
    app = websocket.app
    reauth_interval = app.state.settings.ws_reauth_interval_seconds
    async with app.state.broadcaster.subscribe() as queue:
        await websocket.send_json({"type": "ready"})
        while True:
            try:
                message = await asyncio.wait_for(queue.get(), timeout=reauth_interval)
            except TimeoutError:
                # Periodically re-check the token so a revocation drops the live
                # connection in-flight (NFR-SEC-008).
                if not await _authorize(app, token):
                    await websocket.close(code=1008)
                    return
                continue
            await websocket.send_json(message)
