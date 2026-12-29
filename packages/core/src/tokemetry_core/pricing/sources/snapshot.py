"""The price list that ships with the package, for the first start of a server.

Written by ``tools/update_price_snapshot.py`` from LiteLLM's price database
(https://github.com/BerriAI/litellm, Copyright (c) 2023 Berri AI, MIT License),
in the same shape, so the same import reads it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: Location of the snapshot inside the package.
SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "data" / "litellm_prices.json"


def load_snapshot() -> dict[str, Any]:
    """Return the shipped price list."""
    data: dict[str, Any] = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    return data
