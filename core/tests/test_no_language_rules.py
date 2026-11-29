"""The life-graph path reads no word of any language: the modules the structural gate, the segmenter, the
date resolver, the extraction call, the open list and intake's gate path are made of hold no regex with
letters (the ratchet's own check, `scripts/ci/language_rules.py`), and the v0.1.6 gate's word lists are
gone."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

import pisa.domain
from pisa.domain import email_keys

ROOT = Path(__file__).resolve().parents[2]
PISA = ROOT / "core" / "pisa"
MODULES = (
    "domain/gate.py",
    "domain/mail_segments.py",
    "domain/when.py",
    "brain/extraction.py",
    "services/intake.py",
    "services/open_list.py",
    "services/storyline_chat.py",
    "domain/chat_turn.py",
    "brain/storyline_tools.py",
)
# the names of the v0.1.6 gate's word tables and rules (domain/mail_events.py)
GONE = ("_INJECTION", "_REPLY_OR_FORWARD", "_PROMISE", "_LATER", "_GRANTED", "_WAITS", "_ASKS", "rule_keys")


def _rules() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "language_rules", ROOT / "scripts" / "ci" / "language_rules.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("path", MODULES)
def test_no_language_rules(path: str) -> None:
    assert (PISA / path).is_file(), path
    assert _rules().regex_sites([PISA / path]) == []


def test_no_language_rules_in_the_gate_path_names() -> None:
    assert not (PISA / "domain" / "mail_events.py").exists()  # replaced by domain/gate.py, not kept beside it
    for path in MODULES:
        text = (PISA / path).read_text()
        for name in GONE:
            assert name not in text, (path, name)
    assert "import re" not in (PISA / "domain" / "gate.py").read_text()
    assert not hasattr(pisa.domain, "mail_events")
    assert not (PISA / "domain" / "chat_events.py").exists()  # the chat word tables went with it
    # the one label table that reached the gate through `rule_keys` stays for its other caller only
    assert "rule_keys" not in (PISA / "domain" / "email_keys.py").read_text()


def test_the_ratchet_sees_a_word_in_a_pattern(tmp_path: Path) -> None:
    rules = _rules()
    sample = tmp_path / "sample.py"
    sample.write_text("import re\nA = re.compile(r'wrote:')\nB = re.compile(r'^\\s*>')\n")
    assert [s.line for s in rules.regex_sites([sample])] == [2]
    assert email_keys.found_keys("Order n. ORD-1234") is not None  # its other caller still has its rules
