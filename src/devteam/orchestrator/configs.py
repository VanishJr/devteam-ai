"""The five variants as configurations of one engine.

`single-oneshot`, `single-iter`, `team-notester`, `team-noplanner` and `team`. The four
iterative ones make the same sequence of calls from the same templates and differ in two
switches only: whether there is a plan call, and whether the tests are written without
sight of the code. They share the engine, the token cap, the sandbox and the logging.

A configuration holds only what differs between variants. The model, the effort level,
the token cap, the iteration limit and the sandbox limits are the same for every variant
and come from the settings, so they have no field here. The table of the variants is in
docs/protocol.md, section 3.

Requirements (docs/requirements.md): F12, E2, E3.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Self

from pydantic import model_validator

from devteam.domain.models import FrozenModel


class VariantConfig(FrozenModel):
    """What one variant switches on in the engine."""

    name: str
    # False only for `single-oneshot`: one call, no tests, no loop.
    iterative: bool
    # Switch 1: the run starts with a plan call.
    plan_call: bool
    # Switch 2: the tests are written without sight of the code.
    blind_tests: bool

    @model_validator(mode="after")
    def no_switch_without_the_loop(self) -> Self:
        """Reject a variant that has a plan call or blind tests but no loop to use them in."""
        if not self.iterative and (self.plan_call or self.blind_tests):
            raise ValueError("a variant without the loop has no plan call and no tests")
        return self


_CONFIGS = (
    VariantConfig(name="single-oneshot", iterative=False, plan_call=False, blind_tests=False),
    VariantConfig(name="single-iter", iterative=True, plan_call=False, blind_tests=False),
    VariantConfig(name="team-notester", iterative=True, plan_call=True, blind_tests=False),
    VariantConfig(name="team-noplanner", iterative=True, plan_call=False, blind_tests=True),
    VariantConfig(name="team", iterative=True, plan_call=True, blind_tests=True),
)

# Read-only: variant name -> configuration, in the order of the protocol table.
VARIANTS: Mapping[str, VariantConfig] = MappingProxyType({c.name: c for c in _CONFIGS})


def get_variant(name: str) -> VariantConfig:
    """Return the configuration of the variant `name`. Raises ValueError for an unknown name."""
    if name not in VARIANTS:
        raise ValueError(f"unknown variant {name!r}; the variants are: {', '.join(VARIANTS)}")
    return VARIANTS[name]
