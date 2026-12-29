"""Refresh the price list that ships with the server.

    uv run python tools/update_price_snapshot.py

A new server loads it at its first start, so that usage has a price at once and
also without internet access. After that the server updates its prices by itself
every day, so this file only has to be roughly current: refresh it for a release.

The data comes from LiteLLM (https://github.com/BerriAI/litellm, MIT License),
reduced to the providers and fields that the import reads.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from tokemetry_core.pricing.sources.litellm import DEFAULT_LITELLM_PROVIDERS, SOURCE_FIELDS
from tokemetry_core.pricing.sources.snapshot import SNAPSHOT_PATH
from tokemetry_server.services.litellm_sync import LITELLM_PRICES_URL


def reduce(data: dict[str, object]) -> dict[str, dict[str, object]]:
    """Keep the imported providers and the fields the import reads."""
    kept: dict[str, dict[str, object]] = {}
    for model, entry in sorted(data.items()):
        if isinstance(entry, dict) and entry.get("litellm_provider") in DEFAULT_LITELLM_PROVIDERS:
            fields = {name: entry[name] for name in SOURCE_FIELDS if entry.get(name) is not None}
            if "input_cost_per_token" in fields and "output_cost_per_token" in fields:
                kept[model] = fields
    return kept


def main() -> None:
    """Fetch, reduce and write the snapshot."""
    with urllib.request.urlopen(LITELLM_PRICES_URL, timeout=60) as response:
        models = reduce(json.load(response))
    # One model per line, so that a refresh is readable as a diff.
    lines = (f"{json.dumps(name)}: {json.dumps(entry)}" for name, entry in models.items())
    text = "{\n" + ",\n".join(lines) + "\n}\n"
    Path(SNAPSHOT_PATH).write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(models)} models, {len(text) // 1024} KiB -> {SNAPSHOT_PATH}")


if __name__ == "__main__":
    main()
