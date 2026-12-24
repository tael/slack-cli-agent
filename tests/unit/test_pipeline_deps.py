import dataclasses

import pytest
from pipeline_kwargs import BUNDLES, bundle_field_owners, route_pipeline_kwargs

# Fields the bundles do not default.
REQUIRED = {
    f.name: object()
    for cls in BUNDLES.values()
    for f in dataclasses.fields(cls)
    if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
}


def test_bundle_field_names_are_unique_across_bundles() -> None:
    total = sum(len(dataclasses.fields(cls)) for cls in BUNDLES.values())
    assert len(bundle_field_owners()) == total


def test_route_moves_each_name_into_its_bundle_and_keeps_the_rest() -> None:
    routed = route_pipeline_kwargs({**REQUIRED, "plan_gate_responses": 3, "intake_ack_after_sec": 3.0, "unbundled": 1})
    assert routed["plan"].plan_gate_responses == 3
    assert routed["ack"].intake_ack_after_sec == 3.0
    assert routed["unbundled"] == 1
    assert set(routed) == {"unbundled", *BUNDLES}


def test_bundle_defaults_match_the_constructor_defaults() -> None:
    routed = route_pipeline_kwargs(REQUIRED)
    assert routed["plan"].main_direct_reads is False
    assert routed["ack"].intake_ack_after_sec == 12.0


def test_bundles_are_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        route_pipeline_kwargs(REQUIRED)["plan"].plan_gate_responses = 3
