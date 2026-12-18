import dataclasses

import pytest
from pipeline_kwargs import BUNDLES, bundle_field_owners, route_pipeline_kwargs

# Fields the bundles do not default.
REQUIRED = {"watch_results": object()}


def test_bundle_field_names_are_unique_across_bundles() -> None:
    total = sum(len(dataclasses.fields(cls)) for cls in BUNDLES.values())
    assert len(bundle_field_owners()) == total


def test_route_moves_each_name_into_its_bundle_and_keeps_the_rest() -> None:
    routed = route_pipeline_kwargs({**REQUIRED, "plan_steps": True, "intake_ack_after_sec": 3.0, "now": 1})
    assert routed["plan"].plan_steps is True
    assert routed["ack"].intake_ack_after_sec == 3.0
    assert routed["now"] == 1
    assert set(routed) == {"now", *BUNDLES}


def test_bundle_defaults_match_the_constructor_defaults() -> None:
    routed = route_pipeline_kwargs(REQUIRED)
    assert routed["plan"].plan_intake_schema == 1
    assert routed["ack"].intake_ack_after_sec == 12.0


def test_bundles_are_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        route_pipeline_kwargs(REQUIRED)["plan"].plan_steps = True
