"""Source adapters.

Each adapter module has read(spec, ctx) -> list[Item] (newest first is not required) and may
have enrich(item, spec, ctx) (fetch the full text right before posting) and
prefetch(specs, ctx, ready=None) (batch requests for many sources at once; it calls
ready(specs) as soon as those sources can be read, so their reads start early).
"""
from __future__ import annotations

from . import feed, jsonapi, scrape, steam

REGISTRY = {
    "steam": steam,
    "feed": feed,
    "json": jsonapi,
    "scrape": scrape,
}


def prefetch(specs, ctx) -> None:
    """Let adapters that can batch (Steam) warm their cache before the per-source reads."""
    for kind, mod in REGISTRY.items():
        fn = getattr(mod, "prefetch", None)
        if fn:
            fn([s for s in specs if s.type == kind], ctx)
