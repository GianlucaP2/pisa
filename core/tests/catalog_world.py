"""A small valid catalog written to a temp folder, for the catalog's tests. Invented content only: two
playbooks (a sale and the generic `matter`), one source, one skill. Each test edits a copy and says what it
broke."""

import shutil
from pathlib import Path

from pisa.catalog import BUILTIN_ROOT


def kind(
    name: str,
    act: str,
    author: str,
    category: str,
    refers_to: str = "required",
    extra: str = "",
    langs: tuple[str, ...] = ("en", "it"),
) -> str:
    examples = "".join(
        f'[[kinds.{name}.examples]]\nlang = "{lang}"\ntext = "Invented {name} {lang}."\n' for lang in langs
    )
    return (
        f'[kinds.{name}]\nact = "{act}"\nauthor = "{author}"\nrefers_to = "{refers_to}"\n'
        f'category = "{category}"\n{extra}guideline = "What {name} is."\n{examples}'
    )


SALE = (
    'schema = 1\nname = "sale"\nguideline = "The user sells something."\nidentity = "key"\n'
    'entity_kind = "order"\nstakes = "money"\nstates = ["sold", "shipped", "delivered", "cancelled"]\n'
    '[terminal]\ndelivered = "done"\ncancelled = "cancelled"\n'
    '[[start]]\nevent = "order_placed"\ndebtor = "owner"\n'
    + kind("order_placed", "report_done", "any", "notification", "optional")
    + kind("shipped", "report_done", "any", "delivery")
    + kind("delivered", "report_done", "any", "delivery")
    + kind("cancelled", "refuse_or_cancel", "any", "notification")
    + '[[rules]]\nevent = "order_placed"\nfrom = ["@new"]\nto = "sold"\n'
    '[[rules]]\nevent = "shipped"\nfrom = ["sold"]\nto = "shipped"\n'
    '[[rules]]\nevent = "delivered"\nfrom = ["sold", "shipped"]\nto = "delivered"\n'
    '[[rules]]\nevent = "cancelled"\nfrom = ["sold", "shipped"]\nto = "cancelled"\n'
    '[actions]\nship = { kind = "do", task = true }\nwatch = { kind = "check" }\n'
    '[[placements]]\nstate = "sold"\nkey = "ship"\nsource = "asked"\n'
    '[[placements]]\nstate = "shipped"\nkey = "watch"\nsource = "later"\nafter_days = 2\n'
    '[roles]\ncourier = {}\n[waiting]\nshipped = "courier"\n[expect]\nshipped = 3\n'
    '[effects]\nsold = [{ kind = "time", key = "ship_deadline", unless_task = "watch" }]\n'
    'shipped = [{ kind = "people", key = "waiting_on_courier" }]\n'
    '[labels.en]\nwhat = "sale"\nstates = { sold = "sold", shipped = "shipped", delivered = "delivered", '
    'cancelled = "cancelled" }\nroles = { courier = "the courier" }\n'
    '[labels.en.actions.ship]\ntitle = "Ship the parcel"\nnext = "ship the parcel"\n'
    'todo = "ship the parcel"\n'
)

MATTER = (
    'schema = 1\nname = "matter"\nguideline = "Any other request, promise or offer."\nidentity = "thread"\n'
    'entity_kind = "case"\nstakes = "normal"\nfallback = true\n'
    'states = ["requested", "promised", "answered", "awaiting", "offered", "resolved", "dropped"]\n'
    '[terminal]\nresolved = "done"\ndropped = "cancelled"\n'
    + "".join(
        f'[[start]]\nevent = "{k}"\n'
        for k in (
            "request_to_owner",
            "owner_promise",
            "owner_request",
            "promise_to_owner",
            "offer_to_owner",
            "owner_offer",
        )
    )
    + kind(
        "request_to_owner",
        "request",
        "counterpart",
        "action_required",
        "optional",
        'request = "opens"\nrequest_if = "debtor_owner"\n',
    )
    + kind("owner_promise", "promise", "owner", "info", "optional")
    + kind("owner_request", "request", "owner", "info", "optional")
    + kind("promise_to_owner", "promise", "counterpart", "notification", "optional")
    + kind("offer_to_owner", "offer", "counterpart", "notification", "optional")
    + kind("owner_offer", "offer", "owner", "info", "optional")
    + kind(
        "owner_replied",
        "report_done",
        "owner",
        "info",
        "required",
        'request = "settles"\nrequest_if = "actor_owner"\n',
    )
    + kind("acknowledged", "accept", "any", "info")
    + kind("declined", "refuse_or_cancel", "any", "notification")
    + '[[rules]]\nevent = "request_to_owner"\nfrom = ["@new", "requested"]\nto = "requested"\n'
    'actor = "other"\n'
    '[[rules]]\nevent = "owner_promise"\nfrom = ["@new", "requested", "offered"]\nto = "promised"\n'
    'actor = "owner"\n'
    '[[rules]]\nevent = "owner_replied"\nfrom = ["requested", "promised"]\nto = "answered"\nactor = "owner"\n'
    '[[rules]]\nevent = "acknowledged"\nfrom = ["answered", "awaiting"]\nto = "resolved"\n'
    '[[rules]]\nevent = "owner_request"\nfrom = ["@new", "answered"]\nto = "awaiting"\nactor = "owner"\n'
    '[[rules]]\nevent = "promise_to_owner"\nfrom = ["@new", "answered"]\nto = "awaiting"\nactor = "other"\n'
    '[[rules]]\nevent = "offer_to_owner"\nfrom = ["@new"]\nto = "offered"\nactor = "other"\n'
    '[[rules]]\nevent = "owner_offer"\nfrom = ["@new"]\nto = "awaiting"\nactor = "owner"\n'
    '[[rules]]\nevent = "declined"\nfrom = ["requested", "promised", "answered", "awaiting", "offered"]\n'
    'to = "dropped"\n'
    '[actions]\nreply = { kind = "reply", task = true }\n'
    '[[placements]]\nstate = "requested"\nkey = "reply"\nsource = "asked"\n'
    '[roles]\nperson = {}\n[waiting]\nawaiting = "person"\n'
    '[effects]\nrequested = [{ kind = "people", key = "person_waiting_on_owner" }]\nresolved = []\n'
    '[labels.en]\nwhat = "request"\nstates = { requested = "requested", promised = "promised", '
    'answered = "answered", awaiting = "awaiting", offered = "offered", resolved = "resolved", '
    'dropped = "dropped" }\nroles = { person = "the other person" }\n'
    '[labels.en.actions.reply]\ntitle = "Reply to {who}"\nnext = "reply to {who}"\ntodo = "reply"\n'
)

SOURCE = (
    'schema = 1\nname = "notes"\nadapter = "adapter:NotesSource"\nextraction = "model"\n'
    'authors = ["owner", "unknown"]\norigins = ["new"]\ntext_days = 14\ntrust = "owner"\ncursor = "token"\n'
    'erase = "notes"\n[[emits]]\nfact = "note_sent"\nkind = "shipped"\n'
)
ADAPTER = (
    "class NotesSource:\n    def changes(self, cursor): ...\n    def segments(self, raw): ...\n"
    "    def structured(self, raw): ...\n    def purge(self, ref): ...\n"
)

SKILL = (
    "---\nname: tidy-notes\ndescription: Use when the user asks to tidy a list of notes.\nmetadata:\n"
    '  pisa.status: reviewed\n  pisa.title: "Tidy notes"\n  pisa.tools: "read_notes, add_note"\n---\n'
    "Keep the list short.\n"
)

DRAFT_SKILL = SKILL.replace("tidy-notes", "half-done").replace("reviewed", "draft")


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make(root: Path, *, builtin_files: bool = True) -> Path:
    """The vocabulary and tiers of the built-in catalog, plus the invented packages above."""
    if builtin_files:
        for name in ("vocabulary.toml", "tiers.toml", "retention.toml"):
            shutil.copy(BUILTIN_ROOT / name, root / name)
        shutil.copytree(BUILTIN_ROOT / "locales", root / "locales")
        shutil.copytree(BUILTIN_ROOT / "senses", root / "senses")
    write(root, "playbooks/sale.toml", SALE)
    write(root, "playbooks/matter.toml", MATTER)
    write(root, "sources/notes/source.toml", SOURCE)
    write(root, "sources/notes/adapter.py", ADAPTER)
    write(root, "skills/tidy-notes/SKILL.md", SKILL)
    write(root, "skills/tidy-notes/references/more.md", "A longer note.\n")
    write(root, "skills/half-done/SKILL.md", DRAFT_SKILL)
    return root


def edit(root: Path, rel: str, old: str, new: str) -> None:
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert old in text, (rel, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
