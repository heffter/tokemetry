"""FastAPI application factory.

Wires configuration, the async database engine, and routers. On startup it
optionally runs migrations to head and stores the engine, session factory,
dialect name, and cost function on ``app.state`` for dependencies to use.
The cost function is a no-op placeholder here; the cost engine task injects
the real implementation.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import RequestResponseEndpoint
from starlette.types import Scope
from tokemetry_core.models import UsageEvent

from tokemetry_server import __version__
from tokemetry_server.api import alerts, ingest, pricing, query, stream, tokens, v2
from tokemetry_server.api.auth import is_known_token
from tokemetry_server.api.body_limit import BodyLimitMiddleware
from tokemetry_server.api.security import (
    CONTENT_SECURITY_POLICY,
    HSTS_VALUE,
    SECURE_HEADERS,
    is_api_path,
    is_health_path,
    is_ingest_path,
    rate_key,
)
from tokemetry_server.config import Settings, get_settings
from tokemetry_server.db.migrate import upgrade_to_head
from tokemetry_server.db.session import create_engine, create_session_factory
from tokemetry_server.ops.sqlite_backup import run_due_backup, sqlite_path
from tokemetry_server.providers import build_registry
from tokemetry_server.services.alerting.engine import AlertEngine
from tokemetry_server.services.alerting.notifiers import build_notifiers
from tokemetry_server.services.alerting.seed import seed_default_alert_rules
from tokemetry_server.services.billing_mode import settle_known_plans, settle_overrides
from tokemetry_server.services.broadcast import Broadcaster
from tokemetry_server.services.channel_config import resolve_channel_settings
from tokemetry_server.services.cost import CostEngine
from tokemetry_server.services.cost_worker import sweep_uncosted_costs
from tokemetry_server.services.litellm_sync import PriceListError
from tokemetry_server.services.price_updates import (
    load_shipped_prices,
    update_prices_if_due,
)
from tokemetry_server.services.pricing_repo import load_pricing_table, seed_default_pricing
from tokemetry_server.services.rate_limit import RateLimiter
from tokemetry_server.services.registries import seed_default_providers
from tokemetry_server.services.registry_backfill import RegistryBackfill
from tokemetry_server.services.retention import resolve_retention_policy
from tokemetry_server.services.retention_worker import run_retention_sweep
from tokemetry_server.services.sources import SourceRevokedError
from tokemetry_server.services.subscriptions import settle_requested

#: Type of the per-event cost function stored on app state.
CostFn = Callable[[UsageEvent], "Decimal | None"]


class SpaStaticFiles(StaticFiles):
    """Static file server with single-page-app history fallback.

    The dashboard routes with HTML5 history mode (``createWebHistory``), so a
    deep link such as ``/trends`` has no matching file on disk. Starlette's
    ``html=True`` only maps *directories* to ``index.html``; it still 404s for
    unknown paths, which means a refresh or bookmark of any non-root route
    returns ``{"detail":"Not Found"}`` instead of the app. This serves
    ``index.html`` for those paths so the client router can resolve them.

    Two path prefixes are excluded from the fallback so they keep their real
    404s instead of masquerading as the app: ``assets/*`` (a missing build
    chunk must surface as an error, not silently return HTML) and ``api/*`` (an
    unknown API route must stay a JSON 404; this mount is last in the route
    table, so unmatched ``/api`` paths reach it).
    """

    #: Path prefixes that must keep their genuine 404 instead of the SPA shell.
    _NO_FALLBACK_PREFIXES = ("assets", "api")

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404 and not path.startswith(
                self._NO_FALLBACK_PREFIXES
            ):
                return await super().get_response("index.html", scope)
            raise


async def _build_cost_engine(
    session_factory: async_sessionmaker[AsyncSession], dialect_name: str
) -> CostEngine:
    """Seed default prices, load the table, and build the cost engine."""
    async with session_factory() as session:
        await seed_default_pricing(session, dialect_name)
        await session.commit()
        table = await load_pricing_table(session)
    return CostEngine(table, build_registry())


async def _alert_loop(
    engine: AlertEngine,
    session_factory: async_sessionmaker[AsyncSession],
    interval: float,
) -> None:
    """Periodically evaluate alert rules until cancelled."""
    while True:
        await asyncio.sleep(interval)
        try:
            async with session_factory() as session:
                await engine.run(session)
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("alert evaluation failed: {}", exc)


#: Events priced per transaction. A SQLite database has one writer at a time, so
#: a long transaction would make uploads and sign-ins wait, on slow hardware
#: longer than they are willing to. Each one also totals the days it touched
#: again, so very short ones take far longer altogether.
_COST_COMMIT_EVERY = 250
#: Seconds between two of those transactions. SQLite does not queue its writers:
#: one that waits looks again every 0.1 s and would find the next transaction.
_COST_PAUSE_SECONDS = 0.25


async def sweep_costs_in_chunks(
    session_factory: async_sessionmaker[AsyncSession],
    batch_size: int,
    billing_mode_overrides: Mapping[str, str],
    roots: Sequence[str],
) -> int:
    """Price up to ``batch_size`` events in short transactions; return the count."""
    priced = 0
    while priced < batch_size:
        limit = min(_COST_COMMIT_EVERY, batch_size - priced)
        async with session_factory() as session:
            count = await sweep_uncosted_costs(session, limit, billing_mode_overrides, roots)
            await session.commit()
        priced += count
        if count < limit:
            break
        await asyncio.sleep(_COST_PAUSE_SECONDS)
    return priced


#: Pause between two sweeps while there is more to price.
_COST_BACKLOG_SECONDS = 1.0


async def _book_subscriptions(
    session_factory: async_sessionmaker[AsyncSession],
    billing_mode_overrides: Mapping[str, str],
    roots: Sequence[str],
) -> None:
    """Book usage anew after a change of the subscriptions; never stop the pricing."""
    try:
        booked = await settle_requested(
            session_factory, billing_mode_overrides, roots, _COST_PAUSE_SECONDS
        )
        if booked:
            logger.info("subscriptions: {} events are booked otherwise", booked)
    except Exception as exc:
        logger.warning("booking of subscriptions failed, trying again: {}", exc)


async def _cost_loop(
    session_factory: async_sessionmaker[AsyncSession],
    interval: float,
    batch_size: int,
    billing_mode_overrides: Mapping[str, str],
    roots: Sequence[str],
) -> None:
    """Periodically price uncosted events out of the ingest path (FR-COST-009)."""
    delay = interval
    settled = False
    while True:
        await asyncio.sleep(delay)
        delay = interval
        try:
            if not settled:
                async with session_factory() as session:
                    await settle_known_plans(
                        session, billing_mode_overrides, datetime.now(UTC)
                    )
                    again = await settle_overrides(session, billing_mode_overrides)
                    await session.commit()
                settled = True
                if again:
                    logger.info("billing mode overrides: {} events are priced again", again)
            await _book_subscriptions(session_factory, billing_mode_overrides, roots)
            priced = await sweep_costs_in_chunks(
                session_factory, batch_size, billing_mode_overrides, roots
            )
            if priced >= batch_size:
                # A backlog, such as the history of a new collector: go on soon.
                delay = min(interval, _COST_BACKLOG_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("cost worker sweep failed: {}", exc)


async def _retention_loop(
    session_factory: async_sessionmaker[AsyncSession],
    interval: float,
    batch_size: int,
    dedup_window_seconds: float,
) -> None:
    """Periodically delete rows past their retention policy (Task 70.2)."""
    while True:
        await asyncio.sleep(interval)
        try:
            async with session_factory() as session:
                policy = await resolve_retention_policy(session)
                await run_retention_sweep(
                    session,
                    policy,
                    datetime.now(UTC),
                    batch_size=batch_size,
                    dedup_window_seconds=dedup_window_seconds,
                )
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("retention sweep failed: {}", exc)


#: How often the backup loop looks whether a backup is due.
_BACKUP_CHECK_SECONDS = 900.0


async def _backup_loop(source: Path, directory: Path, settings: Settings) -> None:
    """Take a copy of a SQLite database whenever one is due."""
    interval = timedelta(hours=settings.backup_interval_hours)
    while True:
        try:
            created = await asyncio.to_thread(
                run_due_backup,
                source,
                directory,
                interval,
                settings.backup_keep,
                datetime.now(UTC),
            )
            if created is not None:
                logger.info("database backup written: {}", created)
        except Exception as exc:
            logger.error("database backup failed: {}", exc)
        await asyncio.sleep(_BACKUP_CHECK_SECONDS)


#: Seconds after the start, and between two looks whether a price check is due.
#: A failed check is therefore repeated after this time.
_PRICE_CHECK_SECONDS = 1800.0
_PRICE_FIRST_CHECK_SECONDS = 20.0


async def _price_loop(
    app: FastAPI, client: httpx.AsyncClient, interval: timedelta, replace_cost_fn: bool
) -> None:
    """Fetch the public price list whenever a check is due."""
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    delay = _PRICE_FIRST_CHECK_SECONDS
    while True:
        await asyncio.sleep(delay)
        delay = _PRICE_CHECK_SECONDS
        try:
            update = await update_prices_if_due(session_factory, client, interval)
            if replace_cost_fn and update is not None and (update.added or update.changed):
                async with session_factory() as session:
                    table = await load_pricing_table(session)
                app.state.cost_fn = CostEngine(table, build_registry()).cost
        except PriceListError as exc:
            logger.warning("prices not updated, trying again later: {}", exc)
        except Exception as exc:
            logger.error("price update failed: {}", exc)


def create_app(settings: Settings | None = None, cost_fn: CostFn | None = None) -> FastAPI:
    """Build the FastAPI application.

    Args:
        settings: Configuration; the process singleton when omitted.
        cost_fn: Per-event cost function; overrides the built-in cost engine
            (used by tests). When omitted the real engine is built at
            startup from the seeded pricing table.
    """
    resolved = settings if settings is not None else get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if resolved.auto_migrate:
            upgrade_to_head(resolved.sync_database_url)
        engine = create_engine(resolved)
        session_factory = create_session_factory(engine)
        dialect_name = engine.dialect.name
        if resolved.price_updates_enabled:
            async with session_factory() as price_session:
                await load_shipped_prices(price_session, datetime.now(UTC))
                await price_session.commit()
        if cost_fn is not None:
            active_cost_fn: CostFn = cost_fn
        else:
            active_cost_fn = (await _build_cost_engine(session_factory, dialect_name)).cost
        async with session_factory() as registry_session:
            await seed_default_providers(registry_session)
            await RegistryBackfill(
                registry_session, resolved.data_quality_dedup_window_seconds
            ).run()
            await registry_session.commit()
        if resolved.seed_default_alerts:
            async with session_factory() as seed_session:
                await seed_default_alert_rules(seed_session)
                await seed_session.commit()
        http_client = httpx.AsyncClient(timeout=30.0)
        async with session_factory() as channel_session:
            effective = await resolve_channel_settings(channel_session, resolved)
        alert_engine = AlertEngine(
            build_notifiers(effective, http_client),
            timezone=resolved.timezone,
            stale_thresholds={
                "collector": resolved.source_stale_collector_seconds,
                "gateway": resolved.source_stale_gateway_seconds,
            },
            default_stale_seconds=resolved.source_stale_default_seconds,
        )
        app.state.settings = resolved
        app.state.engine = engine
        app.state.session_factory = session_factory
        app.state.dialect_name = dialect_name
        app.state.cost_fn = active_cost_fn
        app.state.broadcaster = Broadcaster()
        app.state.alert_engine = alert_engine
        app.state.http_client = http_client
        app.state.ingest_rate_limiter = RateLimiter(
            resolved.ingest_rate_capacity, resolved.ingest_rate_per_second
        )
        app.state.query_rate_limiter = RateLimiter(
            resolved.query_rate_capacity, resolved.query_rate_per_second
        )
        # Live count of open WebSocket connections per token, for the per-token
        # connection cap (NFR-SEC-003).
        app.state.ws_connections = {}
        app.state.channel_lock = asyncio.Lock()

        alert_task: asyncio.Task[None] | None = None
        if resolved.alerts_enabled:
            alert_task = asyncio.create_task(
                _alert_loop(alert_engine, session_factory, resolved.alerts_interval_seconds)
            )
        cost_task: asyncio.Task[None] | None = None
        if resolved.cost_worker_enabled:
            cost_task = asyncio.create_task(
                _cost_loop(
                    session_factory,
                    resolved.cost_worker_interval_seconds,
                    resolved.cost_worker_batch_size,
                    resolved.billing_mode_override_map,
                    resolved.project_root_markers,
                )
            )
        price_task: asyncio.Task[None] | None = None
        if resolved.price_updates_enabled:
            price_task = asyncio.create_task(
                _price_loop(
                    app,
                    http_client,
                    timedelta(hours=resolved.price_updates_interval_hours),
                    replace_cost_fn=cost_fn is None,
                )
            )
        backup_task: asyncio.Task[None] | None = None
        if resolved.backup_dir is not None:
            database = sqlite_path(resolved.database_url)
            if database is None:
                logger.warning(
                    "TOKEMETRY_BACKUP_DIR only covers a SQLite file; no backups are "
                    "taken here (see deploy/backup.sh for Postgres)"
                )
            else:
                backup_task = asyncio.create_task(
                    _backup_loop(database, resolved.backup_dir, resolved)
                )
        retention_task: asyncio.Task[None] | None = None
        if resolved.retention_worker_enabled:
            retention_task = asyncio.create_task(
                _retention_loop(
                    session_factory,
                    resolved.retention_worker_interval_seconds,
                    resolved.retention_worker_batch_size,
                    resolved.data_quality_dedup_window_seconds,
                )
            )
        try:
            yield
        finally:
            if price_task is not None:
                price_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await price_task
            if backup_task is not None:
                backup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await backup_task
            if retention_task is not None:
                retention_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await retention_task
            if cost_task is not None:
                cost_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cost_task
            if alert_task is not None:
                alert_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await alert_task
            await http_client.aclose()
            await engine.dispose()

    app = FastAPI(
        title="tokemetry",
        version=__version__,
        summary="Self-hosted multi-machine AI token usage tracking",
        description=(
            "Two API versions coexist during the provider-neutral migration "
            "(FR-INGEST-011/014). **v1** (`/api/v1/*`) is the stable collector "
            "surface and stays wire-compatible for the whole program. **v2** "
            "(`/api/v2/*`) is the provider-neutral surface: batch ingest "
            "(`/ingest/events|limits|aggregates`), pre-flight `validate`, the "
            "published usage-event JSON schema (`/schemas/usage-event`), and "
            "read-only registries. Version is selected by URL path (there is no "
            "content negotiation); clients pin a major version and a bearer "
            "token, and every response carries an `X-Request-ID`."
        ),
        lifespan=lifespan,
        docs_url="/docs" if resolved.api_docs_enabled else None,
        redoc_url="/redoc" if resolved.api_docs_enabled else None,
    )

    @app.exception_handler(SourceRevokedError)
    async def _revoked_source(_: Request, exc: Exception) -> JSONResponse:
        """A revoked source is told so; nothing of its batch is stored."""
        return JSONResponse({"detail": f"source {exc} is revoked"}, status_code=403)

    # Restrictive CORS: no cross-origin access unless an allowlist is set. The
    # dashboard is served same-origin, so the default grants nothing (NFR-SEC-007).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.cors_allow_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _security_guard(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Enforce request-size and query rate limits, and add secure headers.

        Request bodies over ``max_request_bytes`` are refused with 413
        (NFR-SEC-004). Non-ingest API traffic is rate-limited by the query
        bucket keyed per credential (ingest has its own per-endpoint bucket), so
        an ingest burst never starves query reads (FR-INGEST-015); a denied
        request gets 429 with ``Retry-After``. Every response carries the static
        secure headers (NFR-SEC-006).
        """
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                too_large = int(content_length) > resolved.max_request_bytes
            except ValueError:
                too_large = False
            if too_large:
                return JSONResponse(
                    {"detail": "request body too large"}, status_code=413
                )

        path = request.url.path
        if is_api_path(path) and not is_ingest_path(path) and not is_health_path(path):
            retry_after = request.app.state.query_rate_limiter.check(rate_key(request))
            if retry_after is not None:
                return JSONResponse(
                    {"detail": "query rate limit exceeded"},
                    status_code=429,
                    headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
                )

        # A body is read before the endpoint checks the token. Do not take one
        # from a caller without any.
        if (
            is_api_path(path)
            and request.method in ("POST", "PUT", "PATCH")
            and not await is_known_token(
                request.app, request.headers.get("Authorization", "")
            )
        ):
            return JSONResponse(
                {"detail": "Not authenticated"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        response = await call_next(request)
        if not (resolved.api_docs_enabled and path in ("/docs", "/redoc")):
            response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        for header, value in SECURE_HEADERS.items():
            response.headers.setdefault(header, value)
        if resolved.enable_hsts:
            response.headers.setdefault("Strict-Transport-Security", HSTS_VALUE)
        return response

    @app.middleware("http")
    async def _stamp_request_id(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Attach a request id to state and every response (FR-INGEST-016).

        Honors a client-supplied ``X-Request-ID`` when present, otherwise
        generates one, so ingest batches and responses share a correlation id.
        """
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    # Outermost, so that nothing reads more of a body than allowed.
    app.add_middleware(BodyLimitMiddleware, max_bytes=resolved.max_request_bytes)

    app.include_router(ingest.router)
    app.include_router(query.router)
    app.include_router(pricing.router)
    app.include_router(tokens.router)
    app.include_router(alerts.router)
    app.include_router(stream.router)
    app.include_router(v2.router)
    # The OTLP receiver is feature-flagged off by default (D-009); mount it only
    # when enabled so the endpoint is absent otherwise (FR-OTEL-004).
    if resolved.otel_receiver_enabled:
        from tokemetry_server.api.v2 import otel as otel_api

        app.include_router(otel_api.router)

    @app.get("/api/v1/health", tags=["meta"])
    async def health() -> dict[str, str]:
        """Liveness probe (unauthenticated)."""
        return {"status": "ok"}

    # Serve the built dashboard SPA when configured. Mounted last so API and
    # WebSocket routes take precedence. SpaStaticFiles adds the history
    # fallback that ``html=True`` alone does not provide, so deep-link refreshes
    # (e.g. ``/trends``) resolve to ``index.html`` instead of 404ing.
    if resolved.static_dir is not None and resolved.static_dir.is_dir():
        app.mount(
            "/",
            SpaStaticFiles(directory=resolved.static_dir, html=True),
            name="spa",
        )

    return app
