"""Shared FastAPI dependencies: database session and ingest service.

Engine, session factory, and dialect name live on ``app.state`` (set in the
application lifespan) so dependencies are cheap request-scoped accessors.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from tokemetry_server.services.data_quality import DataQualityService
from tokemetry_server.services.ingest import IngestService
from tokemetry_server.services.registries import (
    ModelRegistryService,
    ProviderRegistryService,
)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a session for one request, committing on success.

    Depend on it with ``scope="function"``: it then ends before the response is
    sent. By default FastAPI ends it afterwards, and a commit that fails would
    come after the client was told 200 -- a collector drops its batch on that.
    """
    factory = request.app.state.session_factory
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def get_ingest_service(
    request: Request,
    session: AsyncSession = Depends(get_session, scope="function"),
) -> IngestService:
    """Provide an :class:`IngestService` bound to the request session."""
    settings = request.app.state.settings
    return IngestService(
        session=session,
        dialect_name=request.app.state.dialect_name,
        cost_fn=request.app.state.cost_fn,
        roots=settings.project_root_markers,
        providers=ProviderRegistryService(session),
        models_registry=ModelRegistryService(session),
        data_quality=DataQualityService(
            session, settings.data_quality_dedup_window_seconds
        ),
        unknown_provider_policy=settings.registry_unknown_provider_policy,
    )
