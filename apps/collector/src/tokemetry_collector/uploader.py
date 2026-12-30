"""HTTP uploader for queued batches.

Thin wrapper over an ``httpx.Client`` that POSTs a queued batch to the right
ingest endpoint and reports success/failure as a boolean, so the runner can
decide whether to dequeue or retry. Network errors are treated as
retryable failures, never raised, keeping the daemon alive when the server
is unreachable.
"""

from __future__ import annotations

import httpx
from loguru import logger

from tokemetry_collector.wire import without_plan

#: Batch kind to ingest endpoint path. Limits use the v2 endpoint (Task 76) to
#: carry the account/organization/source/limit dimensions; the server keeps the
#: v1 limits endpoint for older collectors.
_ENDPOINTS = {
    "events": "/api/v1/ingest/events",
    "limits": "/api/v2/ingest/limits",
    "bootstrap": "/api/v1/ingest/bootstrap",
}


#: Unauthenticated liveness probe.
_HEALTH = "/api/v1/health"
#: Endpoints that check the token before they look at the body. An empty body is
#: never stored: ``validate`` stores nothing and ``limits`` refuses it.
_PROBES = {
    "events": "/api/v2/ingest/validate",
    "limits": "/api/v2/ingest/limits",
}
_PROBE_OK = frozenset({httpx.codes.OK, httpx.codes.UNPROCESSABLE_ENTITY})


def _is_tokemetry(response: httpx.Response) -> bool:
    """Whether a health answer is ours; a NAS answers on many ports."""
    try:
        return bool(response.json() == {"status": "ok"})
    except ValueError:
        return False


class Uploader:
    """Uploads batches to the tokemetry server ingest API."""

    def __init__(
        self,
        server_url: str,
        api_token: str,
        client: httpx.Client | None = None,
        timeout: float = 30.0,
    ) -> None:
        """Create the uploader.

        Args:
            server_url: Base URL of the server.
            api_token: Bearer token for authentication.
            client: Optional injected client (for tests); one is created and
                owned when omitted.
            timeout: Per-request timeout in seconds.
        """
        self._base = server_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_token}"}
        self._client = client if client is not None else httpx.Client(timeout=timeout)
        self._owns_client = client is None

    def close(self) -> None:
        """Close the HTTP client if this uploader created it."""
        if self._owns_client:
            self._client.close()

    def check(self) -> str | None:
        """Ask the server whether this collector could upload; store nothing.

        Returns:
            None when the server is reachable and accepts the token for events
            and limits, otherwise what is wrong, in words for the user.
        """
        try:
            health = self._client.get(self._base + _HEALTH)
            if not health.is_success or not _is_tokemetry(health):
                return f"{self._base} answers, but it is not a tokemetry server"
            for kind, path in _PROBES.items():
                status = self._client.post(
                    self._base + path, json={}, headers=self._headers
                ).status_code
                if status == httpx.codes.UNAUTHORIZED:
                    return "the server does not know this api_token"
                if status == httpx.codes.FORBIDDEN:
                    return f"this api_token may not upload {kind} (scope ingest:{kind})"
                if status not in _PROBE_OK:
                    return f"unexpected answer for {kind}: HTTP {status}"
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            return f"cannot reach {self._base}: {exc}"
        return None

    def send(self, kind: str, payload: dict[str, object]) -> bool:
        """POST a batch; return True on a 2xx response, False otherwise.

        Raises:
            KeyError: If ``kind`` is not a known ingest endpoint.
        """
        url = self._base + _ENDPOINTS[kind]
        try:
            response = self._client.post(url, json=payload, headers=self._headers)
        except httpx.HTTPError as exc:
            logger.warning(
                "upload of {} batch failed ({}): {}", kind, type(exc).__name__, self._base
            )
            return False
        if response.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
            older = without_plan(payload)
            if older is not None:
                return self.send(kind, older)
        if response.is_success:
            return True
        logger.warning("upload of {} batch rejected: HTTP {}", kind, response.status_code)
        return False
