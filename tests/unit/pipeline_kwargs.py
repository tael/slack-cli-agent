"""Routes flat ``RequestPipeline`` keyword arguments into the dependency bundles."""

from __future__ import annotations

import dataclasses
from typing import Any

from slack_cli_agent.core.pipeline_deps import (
    AckOptions,
    PeopleLookups,
    PipelineCore,
    PlanOptions,
    ProfileFacts,
    Records,
    ReplyDelivery,
    Seams,
    TurnInspection,
    TurnPolicy,
    WatchPorts,
)

# Constructor argument that carries each bundle, and the bundle class.
BUNDLES: dict[str, type] = {
    "plan": PlanOptions,
    "ack": AckOptions,
    "inspect": TurnInspection,
    "watch": WatchPorts,
    "records": Records,
    "people": PeopleLookups,
    "delivery": ReplyDelivery,
    "policy": TurnPolicy,
    "core": PipelineCore,
    "facts": ProfileFacts,
    "seams": Seams,
}


def bundle_field_owners() -> dict[str, str]:
    """Maps each bundle field name to the argument that carries its bundle."""
    owners: dict[str, str] = {}
    for param, cls in BUNDLES.items():
        for f in dataclasses.fields(cls):
            if f.name in owners:
                raise ValueError(f"{f.name} is in both {owners[f.name]} and {param}")
            owners[f.name] = param
    return owners


def route_pipeline_kwargs(flat: dict[str, Any]) -> dict[str, Any]:
    """Returns the kwargs with bundled names moved into one instance per bundle."""
    owners = bundle_field_owners()
    grouped: dict[str, dict[str, Any]] = {param: {} for param in BUNDLES}
    rest: dict[str, Any] = {}
    for name, value in flat.items():
        if name in owners:
            grouped[owners[name]][name] = value
        else:
            rest[name] = value
    for param, cls in BUNDLES.items():
        rest[param] = cls(**grouped[param])
    return rest
