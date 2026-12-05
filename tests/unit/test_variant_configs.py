"""The five variants are configurations of one engine (backlog B-10, protocol section 3)."""

import pytest
from pydantic import ValidationError

from devteam.orchestrator.configs import VARIANTS, VariantConfig, get_variant

# The two switches of docs/protocol.md, section 3.
SWITCHES = {"plan_call", "blind_tests"}


def test_there_are_exactly_the_five_variants_of_the_protocol() -> None:
    assert list(VARIANTS) == [
        "single-oneshot",
        "single-iter",
        "team-notester",
        "team-noplanner",
        "team",
    ]


def test_every_configuration_is_stored_under_its_own_name() -> None:
    for name, config in VARIANTS.items():
        assert config.name == name


# The table of docs/protocol.md, section 3, written out again by hand.
@pytest.mark.parametrize(
    ("name", "plan_call", "blind_tests"),
    [
        ("single-iter", False, False),
        ("team-notester", True, False),
        ("team-noplanner", False, True),
        ("team", True, True),
    ],
)
def test_an_iterative_variant_has_the_switches_of_the_protocol_table(
    name: str, plan_call: bool, blind_tests: bool
) -> None:
    config = get_variant(name)

    assert config.iterative
    assert config.plan_call is plan_call
    assert config.blind_tests is blind_tests


def test_single_oneshot_has_no_loop_no_plan_call_and_no_tests() -> None:
    config = get_variant("single-oneshot")

    assert not config.iterative
    assert not config.plan_call
    assert not config.blind_tests


@pytest.mark.parametrize(("plan_call", "blind_tests"), [(True, False), (False, True)])
def test_a_variant_without_the_loop_cannot_switch_anything_on(
    plan_call: bool, blind_tests: bool
) -> None:
    with pytest.raises(ValidationError):
        VariantConfig(name="x", iterative=False, plan_call=plan_call, blind_tests=blind_tests)


def test_the_four_iterative_variants_differ_only_in_the_two_switches() -> None:
    iterative = [config for config in VARIANTS.values() if config.iterative]
    assert len(iterative) == 4

    # Take away the name and the two switches: nothing else may differ.
    rest = [config.model_dump(exclude={"name"} | SWITCHES) for config in iterative]
    assert all(fields == rest[0] for fields in rest)

    # The switches form the full two-by-two design, each combination once.
    assert sorted((config.plan_call, config.blind_tests) for config in iterative) == [
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    ]


def test_get_variant_rejects_an_unknown_name_and_lists_the_known_ones() -> None:
    with pytest.raises(ValueError, match="single-oneshot, single-iter"):
        get_variant("team-of-five")


def test_a_configuration_cannot_be_changed() -> None:
    with pytest.raises(ValidationError):
        get_variant("team").plan_call = False


def test_the_table_of_variants_cannot_be_changed() -> None:
    extra = VariantConfig(name="extra", iterative=True, plan_call=True, blind_tests=True)

    with pytest.raises(TypeError):
        VARIANTS["extra"] = extra  # type: ignore[index]
