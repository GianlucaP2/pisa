"""Small builders for the gate's tests: chunks as the source decided them, an extraction as the model gave it,
and one call of `gate.check`. Invented text only."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pisa.catalog.acts import ACT_STATUS
from pisa.domain import gate
from pisa.domain.playbooks import CATALOG

SENT = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class Chunk:
    id: str
    text: str
    author: str = "counterpart"
    origin: str = "new"


def event(
    kind: str,
    quote: str,
    *,
    ids: tuple[str, ...] = ("c0",),
    playbook: str | None = None,
    status: str | None = None,
    refers: str = "new",
    when: str = "",
    keys: tuple[tuple[str, str], ...] = (),
    alt: str = "none",
    conditional: bool = False,
) -> gate.EventOut:
    """One event as the model gives it. The playbook is the first that declares the kind, unless named."""
    named = playbook or next((n for n, pb in CATALOG.playbooks.items() if kind in pb.kinds), "matter")
    act = CATALOG.kinds[kind].act if kind in CATALOG.kinds else "none"
    return gate.EventOut(
        ids, quote, kind, named, status or ACT_STATUS.get(act) or "done", conditional, refers, when, keys,
        "high", alt, "",
    )  # fmt: skip


def check(
    chunks: list[Chunk],
    events: list[gate.EventOut],
    *,
    labels: dict[str, str] | None = None,
    origins: dict[str, str] | None = None,
    effects: list[gate.EffectOut] | None = None,
    slots: dict[str, gate.Slot] | None = None,
    owner: bool = False,
    replying: bool = False,
    lang: str = "en",
    **kw: Any,
) -> gate.Understood:
    """`gate.check` on a scripted answer. A chunk's label is the act of the first event citing it, else
    `none`;
    `labels` and `origins` (what the model says of a chunk's origin) override."""
    label = {c.id: "none" for c in chunks}
    for e in events:
        for cid in e.chunk_ids:
            if cid in label and label[cid] == "none" and e.kind in CATALOG.kinds:
                label[cid] = CATALOG.kinds[e.kind].act
    label.update(labels or {})
    said = [gate.Label(c.id, label[c.id], (origins or {}).get(c.id, c.origin)) for c in chunks]
    got = gate.Extraction(lang, said, events, effects or [])
    seen = gate.Seen(owner, SENT, "Europe/Rome", "sender@example.com", replying)
    return gate.check(seen, chunks, slots or {}, got, **kw)
