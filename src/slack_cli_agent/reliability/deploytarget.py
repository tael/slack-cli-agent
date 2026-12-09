"""Commit that the deploy script set out to put into service.

scripts/deploy.sh writes it before it asks for the restart. The supervisor
reads it to judge the restart against something other than the install
checkout: comparing the checkout with the process it started confirms only
that the two agree, which a checkout nobody updated also does.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DeployTarget:
    head: str
    #: Where the commit came from, for the warning line. May be empty.
    source: str = ""


def read_deploy_target(path: Path | None) -> DeployTarget | None:
    """The recorded target, or None when there is no readable one. A hand
    restart with no deploy behind it leaves no file, and that is not an error:
    the caller then has nothing to compare and says nothing."""
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        head = str(data["head"]).strip()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    if not head:
        return None
    return DeployTarget(head=head, source=str(data.get("source", "")).strip())
