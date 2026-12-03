"""What the live loop is built from, once per process (design 1.2)."""

from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr

from pisa.catalog import load as load_catalog
from pisa.catalog.graph import GraphTypes
from pisa.catalog.loader import Catalog
from pisa.perception import calibrator, retention
from pisa.perception.store import binder as bindermod
from pisa.perception.store import candidates
from pisa.perception.store import questions as questionsmod
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.gate import GateCatalog, check
from pisa.perception.store.grade import Corroboration
from pisa.perception.store.ingest import Gate
from pisa.perception.tools import fieldmap, prompt
from pisa.perception.tools.prompt import Rendered


@dataclass(frozen=True)
class Deps:
    """Built once per process (design 1.2)."""

    catalog: Catalog
    types: GraphTypes
    gate: Gate
    blobs: BlobStore
    binder: bindermod.Weights
    ranking: candidates.Ranking
    field_maps: fieldmap.FieldMaps
    questions: questionsmod.Config
    labels: questionsmod.Labels
    calibration: calibrator.Table
    rule: Corroboration  # the live server refuses to start the steps unless "strict"
    profile: retention.Profile
    rendered: Rendered  # the extraction call's stable prompt (system text and schema)


class NotStrict(RuntimeError):
    """The corroboration rule is not `strict`: the live steps do not start (design 1.2)."""


def build(
    *,
    blob_root: Path,
    secrets_key: SecretStr | None,
    rule: Corroboration,
    profile: str,
    catalog: Catalog | None = None,
) -> Deps:
    """The loop's dependencies from the catalog and the settings; `NotStrict` unless `rule` is strict."""
    if rule != "strict":
        raise NotStrict(rule)
    catalog = catalog or load_catalog()
    gate_catalog = GateCatalog(catalog)
    return Deps(
        catalog=catalog,
        types=catalog.graph,
        gate=lambda observation: check(observation, gate_catalog),
        blobs=BlobStore(blob_root, secrets_key),
        binder=bindermod.load(),
        ranking=candidates.load_ranking(),
        field_maps=fieldmap.load(catalog.graph, catalog.senses),
        questions=questionsmod.load_config(),
        labels=questionsmod.load_labels(),
        calibration=calibrator.load(),
        rule=rule,
        profile=retention.profile(profile),
        rendered=prompt.render(catalog.graph),
    )
