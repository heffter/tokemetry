"""Ingest routes: events, limits, and bootstrap aggregates.

All routes are idempotent and authenticated. A malformed batch is rejected
whole (all-or-nothing) with a 422; sanity-check failures surface as 400.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status

from tokemetry_server.api.auth import Principal, require_allowed_source, require_scopes
from tokemetry_server.api.deps import get_ingest_service
from tokemetry_server.api.schemas import (
    BootstrapIngest,
    EventsIngest,
    IngestResult,
    LimitsIngest,
)
from tokemetry_server.db.backfill import (
    COLLECTOR_SOURCE_NAME,
    LEGACY_COLLECTOR_SOURCE_NAME,
)
from tokemetry_server.scopes import INGEST_EVENTS
from tokemetry_server.services.ingest import IngestService
from tokemetry_server.services.validation import ValidationError

router = APIRouter(prefix="/api/v1/ingest", tags=["ingest"])


def _check_source(principal: Principal, machine: str) -> None:
    """Hold a restricted token to its machines; v1 reports carry no source."""
    require_allowed_source(
        principal, (machine, COLLECTOR_SOURCE_NAME, LEGACY_COLLECTOR_SOURCE_NAME)
    )


async def _publish(request: Request, message: dict[str, object]) -> None:
    """Publish a live event to the WebSocket broadcaster if present."""
    broadcaster = getattr(request.app.state, "broadcaster", None)
    if broadcaster is not None:
        await broadcaster.publish(message)


@router.post("/events", response_model=IngestResult)
async def ingest_events(
    payload: EventsIngest,
    request: Request,
    service: IngestService = Depends(get_ingest_service),
    principal: Principal = Depends(require_scopes(INGEST_EVENTS)),
) -> IngestResult:
    """Ingest a batch of usage events (idempotent, keep-max dedup)."""
    _check_source(principal, payload.machine.name)
    events = [event.to_core(payload.machine.name) for event in payload.events]
    try:
        result = await service.ingest_events(payload.machine, events)
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    await _publish(
        request,
        {"type": "events", "machine": payload.machine.name, "accepted": result.accepted},
    )
    return result


@router.post("/limits", response_model=IngestResult)
async def ingest_limits(
    payload: LimitsIngest,
    request: Request,
    service: IngestService = Depends(get_ingest_service),
    principal: Principal = Depends(require_scopes(INGEST_EVENTS)),
) -> IngestResult:
    """Ingest a batch of limit snapshots."""
    _check_source(principal, payload.machine.name)
    snapshots = [snapshot.to_core(payload.machine.name) for snapshot in payload.snapshots]
    try:
        result = await service.ingest_limits(payload.machine, snapshots)
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    await _publish(
        request,
        {"type": "limits", "machine": payload.machine.name, "accepted": result.accepted},
    )
    return result


@router.post("/bootstrap", response_model=IngestResult)
async def ingest_bootstrap(
    payload: BootstrapIngest,
    service: IngestService = Depends(get_ingest_service),
    principal: Principal = Depends(require_scopes(INGEST_EVENTS)),
) -> IngestResult:
    """Ingest a batch of bootstrap daily aggregates."""
    _check_source(principal, payload.machine.name)
    aggregates = [aggregate.to_core(payload.machine.name) for aggregate in payload.aggregates]
    return await service.ingest_bootstrap(payload.machine, aggregates)
