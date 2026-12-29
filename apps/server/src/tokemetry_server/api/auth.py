"""Bearer-token authentication and scope authorization.

A request is authenticated if its bearer token matches either the configured
bootstrap token (which implicitly holds every scope, FR-SEC-008) or a
non-revoked ``api_tokens`` row. Successful database-token use refreshes
``last_used``. Authentication failures always return a uniform 401 that never
reveals whether a token label exists (FR-SEC-010).

Authorization is scope-based (task 63.4): :func:`require_scopes` builds a
dependency that returns the authenticated :class:`Principal` only when it holds
every required scope, otherwise 403. Ingest-only tokens therefore receive 403 on
query endpoints (FR-INGEST-004).
"""

from __future__ import annotations

import hmac
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from tokemetry_core.usage_v2 import SourceRef, SourceType

from tokemetry_server.config import Settings
from tokemetry_server.db import models
from tokemetry_server.scopes import ALL_SCOPES
from tokemetry_server.security import hash_token

_bearer = HTTPBearer(auto_error=False)


def require_allowed_report(
    principal: Principal, source: SourceRef, machine: str | None
) -> None:
    """Hold a restricted token to its sources, and a collector to its computer.

    A collector stands for one computer, and revoking it stops that computer, so
    one may not call itself by the name of another.
    """
    require_allowed_source(principal, (source.name,))
    if source.type == SourceType.COLLECTOR:
        for name in (source.instance_id, machine):
            if name is not None:
                require_allowed_source(principal, (name,))


def _unauthorized() -> HTTPException:
    """A new 401 for every refusal.

    Never raise a shared instance: Python adds to its traceback each time, which
    keeps the frames of every refused request alive, so anyone without a token
    could fill the memory.
    """
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid bearer token",
        headers={"WWW-Authenticate": "Bearer"},
    )


@dataclass(frozen=True)
class Principal:
    """The authenticated caller: its label, scopes, and optional allowlist."""

    label: str
    scopes: frozenset[str]
    source_allowlist: list[str] | None
    is_bootstrap: bool

    def has_scope(self, scope: str) -> bool:
        """Whether this principal holds ``scope``."""
        return scope in self.scopes


def require_allowed_source(principal: Principal, names: Iterable[str]) -> None:
    """Refuse a report that a restricted token may not make (FR-SEC-004).

    ``names`` are the names the report goes by; one on the allowlist is enough.

    Raises:
        HTTPException: 403 when the token has an allowlist and none is on it.
    """
    if principal.source_allowlist is not None and not set(names) & set(
        principal.source_allowlist
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="this token may not report for that source",
        )


def _matches_bootstrap(token: str, settings: Settings) -> bool:
    """Constant-time comparison against the configured bootstrap token."""
    configured = settings.api_bootstrap_token
    if not configured:
        return False
    # As bytes: comparing str raises for non-ASCII input.
    return hmac.compare_digest(token.encode("utf-8"), configured.encode("utf-8"))


async def is_known_token(app: Starlette, authorization: str) -> bool:
    """Whether an ``Authorization`` header carries a valid token.

    For the check before the body of a request is read; what the token may do is
    decided by :func:`require_scopes`.
    """
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return False
    if _matches_bootstrap(token, app.state.settings):
        return True
    async with app.state.session_factory() as session:
        found = await session.scalar(
            select(models.ApiToken.id).where(
                models.ApiToken.token_hash == hash_token(token),
                models.ApiToken.revoked.is_(False),
            )
        )
    return found is not None


async def require_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    """Authenticate the request, returning the caller :class:`Principal`.

    Raises:
        HTTPException: 401 when no valid token is presented.
    """
    if credentials is None or not credentials.credentials:
        raise _unauthorized()
    token = credentials.credentials
    settings: Settings = request.app.state.settings

    if _matches_bootstrap(token, settings):
        return Principal(
            label="bootstrap",
            scopes=frozenset(ALL_SCOPES),
            source_allowlist=None,
            is_bootstrap=True,
        )

    session_factory = request.app.state.session_factory
    token_hash = hash_token(token)
    async with session_factory() as session:
        principal = await _consume_db_token(session, token_hash)
        if principal is None:
            raise _unauthorized()
        await session.commit()
        return principal


def require_scopes(*required: str) -> Callable[[Principal], Awaitable[Principal]]:
    """Build a dependency requiring the caller to hold every named scope.

    Returns the :class:`Principal` on success; raises 403 when any scope is
    missing (FR-INGEST-004). Authentication (401) is checked first via
    :func:`require_token`.
    """
    needed = frozenset(required)

    async def _dependency(principal: Principal = Depends(require_token)) -> Principal:
        if not needed <= principal.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="insufficient scope"
            )
        return principal

    return _dependency


def require_any_scope(*accepted: str) -> Callable[[Principal], Awaitable[Principal]]:
    """Build a dependency requiring the caller to hold at least one named scope.

    For a read surface that a narrow scope may open as well as a broad one
    (``pricing:read`` or ``query:read`` for the rate cards). Raises 403 when
    the caller holds none of them; authentication (401) is checked first.
    """
    allowed = frozenset(accepted)

    async def _dependency(principal: Principal = Depends(require_token)) -> Principal:
        if not allowed & principal.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="insufficient scope"
            )
        return principal

    return _dependency


async def _consume_db_token(session: AsyncSession, token_hash: str) -> Principal | None:
    """Return the principal for a valid token hash and refresh last_used."""
    result = await session.execute(
        select(models.ApiToken).where(
            models.ApiToken.token_hash == token_hash,
            models.ApiToken.revoked.is_(False),
        )
    )
    token_row = result.scalar_one_or_none()
    if token_row is None:
        return None
    token_row.last_used = datetime.now(UTC)
    return Principal(
        label=token_row.label,
        scopes=frozenset(token_row.scopes or []),
        source_allowlist=list(token_row.source_allowlist)
        if token_row.source_allowlist is not None
        else None,
        is_bootstrap=False,
    )
