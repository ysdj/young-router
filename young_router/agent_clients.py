"""Product names used to tell coding and general-agent clients apart.

The list is data so adding a newly released client does not require another
conditional in request handling.  Its baseline comes from the Agent registry
of the MIT-licensed Magpie project.  Qoder is present by product name for
derived UAs, but its upstream releases commonly send Bun/undici instead; the
credential tag handled by ``proxy.agent_listing`` covers that case.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Final


@lru_cache(maxsize=1)
def agent_ua_prefixes() -> tuple[str, ...]:
    document = json.loads(
        files(__package__).joinpath("agent_clients.json").read_text(encoding="utf-8")
    )
    groups = (
        (
            document.get("ua_prefixes"),
            document.get("extra_ua_prefixes"),
        )
        if isinstance(document, dict)
        else ()
    )
    prefixes: list[str] = []
    for group in groups:
        if not isinstance(group, list) or not all(
            isinstance(item, str) and item for item in group
        ):
            raise ValueError("agent_clients.json has an invalid prefix list")
        prefixes.extend(item.strip().lower() for item in group)
    return tuple(dict.fromkeys(prefixes))


__all__: Final = ["agent_ua_prefixes"]
