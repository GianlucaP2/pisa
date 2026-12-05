"""A catalog lint for replay's hold at `@new` (E1's 0.1.14 note: `_step` and `skips_opening` in
`replay.py` are sound only for the shipped catalog).

The invariant `skips_opening` assumes: a rule taken at `@new` that is not the playbook's opening (the first
rule that takes `@new`) and that closes nothing (no terminal state, no money) is held as a proposal when
outside text alone states it, but only when it lists the opening's own target state in its `from`. A
non-closing `@new` rule that jumps past the opening to some other state and does not list that state would be
applied with no hold, so the lint requires every such rule to be a reviewed alternative opening (a rule that
opens the matter in its own right). A new playbook, or a new `@new` rule, that fails this needs a decision.

Pure: reads the shipped catalog only."""

from collections.abc import Mapping

from pisa.catalog import load
from pisa.catalog.graph import Matter, MatterRule
from pisa.perception.store.replay import NEW

# The reviewed alternative openings of the `matter` playbook (E1, 4 Dec: they take `@new` only, or the opening
# chain, by design: the user's own request, promise or offer, or an offer made to the user).
ALTERNATIVE_OPENINGS = frozenset(
    {
        ("matter", "owner_request"),
        ("matter", "promise_to_owner"),
        ("matter", "offer_to_owner"),
        ("matter", "owner_offer"),
    }
)


def unsound_new_rules(
    matters: Mapping[str, Matter], reviewed: frozenset[tuple[str, str]] = ALTERNATIVE_OPENINGS
) -> list[str]:
    """The `@new` rules of the catalog that would slip past the hold at `@new`."""
    bad: list[str] = []
    for kind, matter in sorted(matters.items()):
        opening = next((r for r in matter.rules if NEW in r.from_), None)
        if opening is None:
            continue
        for rule in matter.rules:
            if NEW not in rule.from_ or rule.event == opening.event:
                continue
            closing = rule.to in matter.state.terminal or rule.money
            if closing or opening.to in rule.from_ or rule.to == opening.to:
                continue  # held for its grade, held as a proposal, or it leads where the opening leads
            if (kind, rule.event) not in reviewed:
                bad.append(f"{kind}.{rule.event}")
    return bad


def test_the_shipped_catalog_keeps_the_hold_at_new_sound() -> None:
    matters = load().graph.matters
    assert matters  # the lint is not vacuous
    assert unsound_new_rules(matters) == []
    # the reviewed list names rules that exist (a rename must not leave a stale pass behind)
    assert {(k, r.event) for k, m in matters.items() for r in m.rules} >= ALTERNATIVE_OPENINGS


def test_the_lint_fails_a_rule_that_jumps_past_the_opening() -> None:
    purchase = load().graph.matters["purchase"]
    jump = MatterRule.model_validate(
        {"event": "lost_in_post", "from": ["@new", "shipped"], "to": "delivery_refused"}
    )
    synthetic = purchase.model_copy(update={"rules": (*purchase.rules, jump)})
    assert unsound_new_rules({"purchase": synthetic}) == ["purchase.lost_in_post"]
    # an unreviewed alternative opening of the generic matter is caught too
    generic = load().graph.matters["matter"]
    other = MatterRule.model_validate({"event": "owner_reminder", "from": ["@new"], "to": "awaiting"})
    synthetic = generic.model_copy(update={"rules": (*generic.rules, other)})
    assert unsound_new_rules({"matter": synthetic}) == ["matter.owner_reminder"]
    # listing the opening's target makes the rule held as a proposal, so it passes
    fixed = MatterRule.model_validate(
        {"event": "lost_in_post", "from": ["@new", "ordered", "shipped"], "to": "delivery_refused"}
    )
    ok = purchase.model_copy(update={"rules": (*purchase.rules, fixed)})
    assert unsound_new_rules({"purchase": ok}) == []
