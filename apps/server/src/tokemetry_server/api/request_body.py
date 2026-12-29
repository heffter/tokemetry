"""Reading the JSON body of an ingest request, compressed or not."""

from __future__ import annotations

import json
import zlib
from typing import Any

from fastapi import HTTPException, Request, status


async def read_json_object(request: Request, max_bytes: int) -> dict[str, Any]:
    """Read, gunzip if needed, size-check, and parse the JSON request body.

    Raises:
        HTTPException: 400 for a body that is not gzip or JSON as announced,
            413 for one that is larger than ``max_bytes`` once unpacked.
    """
    raw = await request.body()
    if "gzip" in request.headers.get("Content-Encoding", "").lower():
        # Unpack no further than the limit: a few KB can hold gigabytes.
        unpacker = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)
        try:
            raw = unpacker.decompress(raw, max_bytes + 1)
        except zlib.error as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid gzip body") from exc
        if len(raw) <= max_bytes and (not unpacker.eof or unpacker.unused_data):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid gzip body")
    if len(raw) > max_bytes:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"batch body exceeds the {max_bytes} byte limit",
        )
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid JSON body") from exc
    if not isinstance(data, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "body must be a JSON object")
    return data
