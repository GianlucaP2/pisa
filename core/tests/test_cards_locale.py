"""The words of a storyline card, of the daily diff and of a task title come from the catalog: each playbook's
`[labels.<locale>]` and the kernel's `locales/<locale>.toml`. None of them is written in `domain/cards.py`."""

import ast
import re
import shutil
from pathlib import Path

import pytest

from pisa.catalog import BUILTIN_ROOT, Catalog, load
from pisa.domain import cards, playbooks
from pisa.domain.cards import CardFacts, Move


def _catalog_with(tmp_path: Path, edits: list[tuple[str, str, str]]) -> Catalog:
    """A copy of the built-in catalog with each (file, old text, new text) edit applied once."""
    root = tmp_path / "catalog"
    root.mkdir()
    for name in ("vocabulary.toml", "tiers.toml", "retention.toml"):
        shutil.copy(BUILTIN_ROOT / name, root / name)
    for folder in ("playbooks", "locales", "skills", "senses"):
        shutil.copytree(BUILTIN_ROOT / folder, root / folder)
    for rel, old, new in edits:
        path = root / rel
        text = path.read_text(encoding="utf-8")
        assert text.count(old) == 1, (rel, old)
        path.write_text(text.replace(old, new), encoding="utf-8")
    return load([root])


def _use(monkeypatch: pytest.MonkeyPatch, cat: Catalog) -> None:
    monkeypatch.setattr(cards, "CATALOG", cat)
    monkeypatch.setattr(playbooks, "CATALOG", cat)


def test_cards_locale_from_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = load()
    edits: list[tuple[str, str, str]] = []
    probes: list[tuple[str, int, str, str, str]] = []
    for n, (name, pb) in enumerate(sorted(base.playbooks.items())):
        en = pb.labels["en"]
        rel = f"playbooks/{name}.toml"
        text = (BUILTIN_ROOT / rel).read_text(encoding="utf-8")
        # a label is replaced only where its line is unique: a state name also keys the terminal table
        state = next(s for s in sorted(en.states) if text.count(f'{s} = "{en.states[s]}"') == 1)
        role = sorted(en.roles)[0]
        task = next(k for k, a in pb.actions.items() if a.task)
        label = en.actions[task]
        probes.append((name, n, state, role, task))
        # each sentinel is new text, so it can only come from the label it replaced
        edits += [
            (rel, f'what = "{en.what}"', f'what = "WHAT{n}"'),
            (rel, f'{state} = "{en.states[state]}"', f'{state} = "STATE{n}"'),
            (rel, f'{role} = "{en.roles[role]}"', f'{role} = "ROLE{n}"'),
            (rel, f'next = "{label.next}"', f'next = "NEXT{n}"'),
            (rel, f'todo = "{label.todo}"', f'todo = "TODO{n}"'),
        ]
    edits += [
        ("locales/en.toml", 'nothing = "nothing"', 'nothing = "NothingEN"'),
        ("locales/en.toml", 'title = "{title} ({ref})"', 'title = "{title} [{ref}]"'),
        ("locales/en.toml", 'new = "New"', 'new = "NewEN"'),
        ("locales/it.toml", 'new = "Nuova"', 'new = "NuovaIT"'),
    ]
    _use(monkeypatch, _catalog_with(tmp_path, edits))

    for name, n, state, role, task in probes:
        card = cards.render(
            CardFacts(
                ref="s1",
                playbook=name,
                state=state,
                waiting_on=role,
                next_task=task,
                who="",
                key="K-1",
                last_day="3 Dec",
            )
        )
        assert card.text == (
            f"[s1] WHAT{n} K-1: STATE{n}. Waiting on: ROLE{n}. Next move for the user: NEXT{n}. "
            "Dates: last event 3 Dec."
        ), name
        diff = cards.diff_line(Move(kind="task", playbook=name, who="", key=None, task=task), False)
        assert diff == f"To do: WHAT{n}: TODO{n}.", name
        bare = playbooks.task_title(task, who="", ref=None, italian=False)
        assert playbooks.task_title(task, who="", ref="R-1", italian=False) == f"{bare} [R-1]"

    # the kernel's own words: the card's "nothing", the diff's "new" label, in English and Italian
    empty = cards.render(
        CardFacts(
            ref="s1",
            playbook="zz",
            state="x",
            waiting_on="none",
            next_task=None,
            who="",
            key=None,
            last_day="3 Dec",
        )
    )
    assert "Next move for the user: NothingEN." in empty.text
    new = Move(kind="new", playbook="zz", who="", key=None, after="x")
    assert cards.diff_line(new, False) == "NewEN: zz: x."
    assert cards.diff_line(new, True) == "NuovaIT: zz: x."


def test_a_changed_label_changes_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    facts = CardFacts(
        ref="s1",
        playbook="refund_support",
        state="granted",
        waiting_on="merchant",
        next_task="refund_arrived",
        who="Ann",
        key="ORD-1",
        last_day="3 Dec",
    )
    _use(monkeypatch, load())
    before = cards.render(facts).text
    assert before == (
        "[s1] refund case ORD-1 with Ann: granted. Waiting on: the shop. "
        "Next move for the user: check the refund arrived. Dates: last event 3 Dec."
    )
    _use(
        monkeypatch,
        _catalog_with(
            tmp_path,
            [
                (
                    "playbooks/refund_support.toml",
                    'roles = { merchant = "the shop" }',
                    'roles = { merchant = "the vendor" }',
                )
            ],
        ),
    )
    assert cards.render(facts).text == before.replace("the shop", "the vendor")


def test_the_counterpart_is_the_kernels_word(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = load()
    name, key = next(
        (n, k)
        for n, pb in sorted(base.playbooks.items())
        for k, a in pb.labels["en"].actions.items()
        if "{who}" in a.next
    )
    facts = CardFacts(
        ref="s1",
        playbook=name,
        state=sorted(base.playbooks[name].states)[0],
        waiting_on="none",
        next_task=key,
        who="",
        key=None,
        last_day="3 Dec",
    )
    _use(monkeypatch, base)
    wording = base.playbooks[name].labels["en"].actions[key].next.format(who="them")
    assert cards.render(facts).text.endswith(f"Next move for the user: {wording}. Dates: last event 3 Dec.")
    _use(
        monkeypatch,
        _catalog_with(
            tmp_path,
            [
                ("locales/en.toml", 'counterpart = "them"', 'counterpart = "CounterpartEN"'),
                ("locales/it.toml", 'counterpart = "la persona"', 'counterpart = "PersonaIT"'),
            ],
        ),
    )
    assert "Next move for the user: " in cards.render(facts).text
    assert cards.render(facts).text.count("CounterpartEN") == 1
    assert playbooks.task_title(key, who="", ref=None, italian=True).endswith("PersonaIT")


def test_cards_py_holds_no_label_literal() -> None:
    source = Path(cards.__file__).read_text(encoding="utf-8")
    retired = {
        "WHAT",
        "STATE",
        "WAITING",
        "NEXT",
        "_TO_DO",
        "_LABEL",
        "_PROPOSED",
        "_MORE",
        "_EVIDENCE",
        "HEADER",
    }
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            assert not names & retired, names
            # no module-level table of words: they are read from the catalog
            assert not any(
                isinstance(n, ast.Constant) and isinstance(n.value, str) for n in ast.walk(node.value)
            )
    base = load()
    words: set[str] = set()
    for pb in base.playbooks.values():
        for labels in pb.labels.values():
            words.update(labels.states.values())
            words.update(labels.roles.values())
            words.update(x for x in (labels.what,) if x)
            for action in labels.actions.values():
                words.update((action.title, action.next, action.todo))
    for locale in base.locales.values():
        words.update((locale.title, locale.counterpart, locale.no_one, *locale.diff.model_dump().values()))
        if locale.card is not None:
            words.update(locale.card.model_dump().values())
    for word in words:
        for piece in re.split(r"\{\w+\}", word):
            if len(re.findall(r"[A-Za-z']+", piece)) >= 2:
                assert piece.strip() not in source, piece
