"""The executor's suite stamp: what makes the switch mean "the tests are green".

CI writes `executor_stamp.json` into the image only when the executor's tests pass (`python -m
pisa_tools.executor_stamp`): the digest of the tools a program may call, the Monty version, the sha256 of the
worker binary it runs and the suite's version. At start-up, with the switch on, the server compares the stamp
with what it is running; any difference, or no stamp, keeps the executor off (`executor_off reason=...`, ids
and digests only). Reads no file but the stamp and the worker, and imports no Monty.
"""

import dataclasses
import hashlib
import json
import sysconfig
from importlib import metadata
from pathlib import Path

from pisa.domain import executor as rules
from pisa.domain.tools import TOOLS

# bumped when the executor's tests (the injection suite included) change what they prove
SUITE_VERSION = "2"  # 2: the scripted injection suite joined
STAMP = Path(__file__).resolve().parents[1] / "executor_stamp.json"
PACKAGE = "pydantic-monty"


@dataclasses.dataclass(frozen=True)
class Stamp:
    tool_list_digest: str
    monty_version: str
    worker_sha256: str
    suite_version: str


def worker_binary() -> Path:
    """The worker's absolute path in this environment, fixed by where the package installs it: never found
    through `PATH` or `MONTY_BIN`."""
    return (Path(sysconfig.get_path("scripts")) / "monty").resolve()


def tool_list_digest() -> str:
    """A hash of the declarations of the tools a program may call (the stubs' source)."""
    rows = [
        {f.name: getattr(row, f.name) for f in dataclasses.fields(row)}
        for row in sorted(TOOLS, key=lambda t: t.name)
        if row.name in rules.STUB_TOOLS and "code" in row.origins
    ]
    text = json.dumps(rows, sort_keys=True, default=lambda v: dict(v) if hasattr(v, "items") else str(v))
    return hashlib.sha256(text.encode()).hexdigest()


def live(binary: Path) -> Stamp:
    """What this server is running."""
    worker = hashlib.sha256(binary.read_bytes()).hexdigest() if binary.is_file() else ""
    try:
        version = metadata.version(PACKAGE)
    except metadata.PackageNotFoundError:
        version = ""
    return Stamp(tool_list_digest(), version, worker, SUITE_VERSION)


def load(path: Path | None = None) -> Stamp | None:
    try:
        return Stamp(**json.loads((path or STAMP).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def mismatch(binary: Path, path: Path | None = None) -> str | None:
    """Why the stamp does not vouch for this server (a closed code), or None when it does."""
    stamped = load(path)
    if stamped is None:
        return "no_stamp"
    now = live(binary)
    if not now.worker_sha256 or not now.monty_version:
        return "no_worker"
    for field in dataclasses.fields(Stamp):
        if getattr(stamped, field.name) != getattr(now, field.name):
            return f"stamp_mismatch:{field.name}"
    return None


def write(binary: Path, path: Path | None = None) -> Stamp:
    stamp = live(binary)
    (path or STAMP).write_text(json.dumps(dataclasses.asdict(stamp), indent=1) + "\n", encoding="utf-8")
    return stamp
