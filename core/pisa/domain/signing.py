"""The signing policy (contract 2.8): which kind of key each signed action needs. Pure rules, no I/O.

- **A key's kind**, ordered `device` < `presence` < `biometric`. `device`: a software key (a client's device
  key, a CLI's file). `presence`: a Secure Enclave key that needs the user's presence (Face ID, Touch ID or
  the passcode). `biometric`: a Secure Enclave key that needs Face ID or Touch ID. A kind is proven, never
  declared: App Attest over the key and its declared kind, or a vouch by a key of at least that kind
  (`services.phone_keys`). A key with no proof is `device`.
- **The policy** is one row on the server: a `minimum` and a floor per action class. A class's floor counts
  only above the minimum (`required`); the class `account` (every other account-level change) needs the
  minimum. `version` grows by one at every change, and every signed text names it, so a signature made under
  an older policy is refused (`policy_changed`).
- **Changing it**: a raise applies at once; a lowering waits `LOWER_DELAY` (24 h) as the one pending change,
  which any key at or above the minimum can cancel. A change that raises one value and lowers another is
  refused: send them apart.
- **Every signed action has one class** (`class_of`): a device op by its op (and, for the voice budget guard,
  its target), an approval by what it does (money, else a send), and the other actions by their name. A route
  that signs and has no class here fails `test_signing_classes`.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, get_args

Kind = Literal["device", "presence", "biometric"]
KINDS: tuple[Kind, ...] = get_args(Kind)
RANK: dict[str, int] = {k: i for i, k in enumerate(KINDS)}
STRONG: Kind = "presence"  # the weakest kind that is more than a file on disk

ActionClass = Literal[
    "account", "send", "money", "egress", "caps_raise", "ai_tier", "saved_approval", "keys", "policy", "erase"
]
CLASSES: tuple[ActionClass, ...] = get_args(ActionClass)
FLOORED: tuple[ActionClass, ...] = tuple(c for c in CLASSES if c != "account")  # `account` is the minimum
# a server with a presence-or-better key: these need presence even when the minimum is lowered to `device`
STRONG_FLOORS: frozenset[ActionClass] = frozenset({"send", "money", "egress", "policy", "keys", "erase"})
# a device op that asks at least this kind whatever the policy says, though its class does not (the class
# `saved_approval` is shared with `perception_key_promotion`)
OP_FLOORS: dict[str, Kind] = {"google_saved_approval": "presence"}
LOWER_DELAY = timedelta(hours=24)

# the signed actions (`services.phone_keys.Action`) other than a device op and an approval
ACTION_CLASSES: dict[str, ActionClass] = {
    # an earned autonomy level: a standing yes to act, sends included (SG-4); Google's read-only saved
    # approval is `saved_approval`
    "autonomy": "send",
    "skill": "account",
    "add_key": "keys",
}
# every device op (`services.phone_keys.DeviceOp`); `voice_budget_guard` is by its target (`class_of`)
DEVICE_OP_CLASSES: dict[str, ActionClass] = {
    "revoke_device": "keys",
    # `egress` (SG-3): where the user's words and data go, a model server, a provider, a places provider, a
    # connector, Google's client and connection; a stolen computer on a server lowered to `device` copies
    # nothing out
    "provider_key": "egress",
    "google_connect": "egress",
    "google_disconnect": "account",
    "place_key": "egress",  # a places provider receives their locations and addresses
    "google_credentials": "egress",
    "messages_retention": "erase",  # a shorter retention deletes messages
    "erase": "erase",
    "connector": "egress",
    "connector_credential": "egress",
    "connector_consent": "egress",
    "model_server": "egress",
    "pairing_offer": "keys",  # a new device gets a device key and a session token
    "pairing_confirm": "keys",
    "paid_ack": "money",
    "conversation": "erase",
    "alias_confirm": "account",
    "google_ai_tier": "ai_tier",
    "voice_budget_guard": "caps_raise",
    "ai_caps_raise": "caps_raise",
    "google_saved_approval": "saved_approval",
    "ai_slot": "egress",
    "signing_policy": "policy",
    "signing_policy_cancel": "account",  # a cancel only keeps the stricter policy: the minimum signs it
    # contract 2.9: reading the second copy of their mail turns a new flow of it to a model on (`egress`);
    # turning it off only stops one; an answer to one of pisa's questions writes only to perception's own
    # store, is undone by erasing it, and is signed because only a device signature is the user's word
    # (design D8, D9; E1 ruled)
    "perception_on": "egress",
    # contract 2.12: the one read of the past days is its own consent, a new flow of older mail to a model
    "perception_backfill": "egress",
    "perception_off": "account",
    "perception_answer": "account",
    # contract 2.10: letting pisa apply a step on its own, from a key it can stand behind, is a standing yes
    # to act later without asking (class `saved_approval`, confirmed)
    "perception_key_promotion": "saved_approval",
    # contract 2.15: downloading all of one family of their data is a bulk copy of it out of the server, to
    # wherever the device puts it (`egress`: GDPR Art. 20 for the owner on a signed device, Art. 32's limit)
    "data_export": "egress",
}


def rank(kind: str) -> int:
    """A kind's place in the order; an unknown kind (never stored: the column is checked) ranks below all."""
    return RANK.get(kind, -1)


def as_kind(value: object) -> Kind:
    """A stored kind as a `Kind`; ValueError for anything else (the columns are checked, so: never)."""
    if value not in RANK:
        raise ValueError("kind")
    return KINDS[RANK[str(value)]]


def at_least(kind: str, floor: str) -> bool:
    return kind in RANK and rank(kind) >= rank(floor)


def strongest(kinds: Iterable[str], default: Kind = "device") -> Kind:
    best: Kind = default
    for k in kinds:
        if k in RANK and rank(k) > rank(best):
            best = KINDS[rank(k)]
    return best


def class_of(
    action: str, op: str | None = None, target: str | None = None, *, money: bool = False
) -> ActionClass:
    """The class of a signed action: a device op by its op (`voice_budget_guard` off is a raise of what the
    AI may spend; on is any account change), an approval by what it does (`money`: it pays, or changes
    Pisa's own code; else a send), the others by name. KeyError for an action or op with no class."""
    if action == "device":
        if op == "voice_budget_guard" and target != "off":
            return "account"
        return DEVICE_OP_CLASSES[str(op)]
    if action in ("approval", "undo"):  # contract 2.10: an undo asks the class of the approval it takes back
        return "money" if money else "send"
    return ACTION_CLASSES[action]


Change = tuple[tuple[str, Kind], ...]  # sorted (name, kind) pairs: `minimum` or a floored class


@dataclass(frozen=True)
class Pending:
    """The one lowering that waits: its id, the change, who asked (a device id) and when it applies."""

    id: str
    change: Change
    requested_by: str | None
    requested_at: datetime
    effective_at: datetime


@dataclass(frozen=True)
class Policy:
    minimum: Kind
    floors: Mapping[str, Kind]
    version: int
    pending: Pending | None = None
    prompt_raise: bool = False  # the one-time offer to raise a headless server's minimum is due

    def required(self, cls: ActionClass) -> Kind:
        """The kind a key needs for this class: the minimum, or the class's floor when it is higher."""
        if cls == "account":
            return self.minimum
        return strongest((self.minimum, self.floors.get(cls, self.minimum)))

    def value(self, name: str) -> Kind:
        """The stored value of `minimum` or a class's floor."""
        return self.minimum if name == "minimum" else self.floors.get(name, self.minimum)

    def in_force(self, name: str) -> Kind:
        """What `minimum` or a class's floor requires now (a floor below the minimum counts as the
        minimum)."""
        return self.minimum if name == "minimum" else self.required(name)  # type: ignore[arg-type]


def initial(strong_key: bool) -> Policy:
    """A new policy: `presence` with the strong floors when a presence-or-better key exists; otherwise (a
    server with no such key, headless only) `device` everywhere, so nobody is locked out of their data."""
    if strong_key:
        floors: dict[str, Kind] = {c: ("presence" if c in STRONG_FLOORS else "device") for c in FLOORED}
        return Policy("presence", floors, 1)
    return Policy("device", dict.fromkeys(FLOORED, "device"), 1)


def parse_change(minimum: str | None, floors: Mapping[str, str] | None) -> Change:
    """The change a request asks, as sorted pairs; ValueError for an unknown kind or class, or nothing."""
    pairs: dict[str, Kind] = {}
    if minimum is not None:
        if minimum not in RANK:
            raise ValueError("minimum")
        pairs["minimum"] = KINDS[rank(minimum)]
    for name, kind in (floors or {}).items():
        if name not in FLOORED or kind not in RANK:
            raise ValueError("floors")
        pairs[name] = KINDS[rank(kind)]
    if not pairs:
        raise ValueError("empty")
    return tuple(sorted(pairs.items()))


def change_text(change: Change) -> str:
    """The change as the signed target: `name=kind` pairs, sorted, joined by `,` (e.g. `minimum=device`)."""
    return ",".join(f"{name}={kind}" for name, kind in change)


Direction = Literal["raise", "lower", "same", "mixed"]


def direction(policy: Policy, change: Change) -> Direction:
    """Whether the change raises (some value goes up, none down), lowers (some down, none up), changes
    nothing, or does both (refused)."""
    ups = [n for n, k in change if rank(k) > rank(policy.value(n))]
    downs = [n for n, k in change if rank(k) < rank(policy.value(n))]
    if ups and downs:
        return "mixed"
    return "raise" if ups else "lower" if downs else "same"


def signer_needs(policy: Policy, change: Change) -> Kind:
    """The kind a key needs to sign this change: the `policy` class's, and at least what each value it
    changes requires now (so a lowering is signed at least at the minimum in force)."""
    return strongest([policy.required("policy"), *(policy.in_force(n) for n, _ in change)])


def apply(policy: Policy, change: Change) -> Policy:
    """The policy after the change: its values set, the version one higher, nothing pending."""
    minimum = policy.minimum
    floors = dict(policy.floors)
    for name, kind in change:
        if name == "minimum":
            minimum = kind
        else:
            floors[name] = kind
    return replace(policy, minimum=minimum, floors=floors, version=policy.version + 1, pending=None)


def effective(policy: Policy, now: datetime) -> Policy:
    """The policy in force at `now`: a pending lowering whose 24 hours have passed counts as applied (the
    stored row catches up at the next write, with the same version)."""
    if policy.pending is not None and policy.pending.effective_at <= now:
        return apply(policy, policy.pending.change)
    return policy


def highest_needed(change: Change) -> Kind:
    return strongest(k for _, k in change)


def canonical_lines(version: int, floor: Kind) -> list[str]:
    """The two lines every signed text gains (contract 2.8): the policy's version and the kind it asks."""
    return [f"policy={version}", f"floor={floor}"]


def parse_change_text(text: str) -> Change:
    """The signed target of `signing_policy` back into a change (`change_text`'s inverse); ValueError."""
    pairs: dict[str, str] = {}
    for item in text.split(","):
        name, sep, kind = item.partition("=")
        if not sep or name in pairs:
            raise ValueError("change")
        pairs[name] = kind
    minimum = pairs.pop("minimum", None)
    change = parse_change(minimum, pairs)
    if change_text(change) != text:
        raise ValueError("change")
    return change
