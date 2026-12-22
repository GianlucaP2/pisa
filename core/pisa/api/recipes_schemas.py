"""REST models: the recipes pisa drafts over its own tools, the gaps it can't fill, and the night's
consolidation changes (`GET /v1/recipes`, and his export: `POST /v1/data/export`, signed)."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from pisa.api.schemas import DateTime
from pisa.domain.consolidation import LABEL_CHARS


class Recipe(BaseModel):
    id: str = Field(description="the recipe's name (kebab-case): what `DELETE /v1/recipes/{id}` takes")
    title: str = Field(description="its title, in his language")
    status: Literal["draft", "kept", "removed"] = Field(
        description="draft: its checks have not all passed; kept: it guides a turn like any skill; removed: "
        "he removed it, or a check failed after keep (never learned again)"
    )
    gap: str = Field(description="the gap it answers, in one line")
    tools: list[str] = Field(description="the tools it may call: only tools pisa already has")
    failed: list[str] = Field(description="the codes its last judgement failed with (empty: none)")
    created_at: DateTime
    kept_at: DateTime | None = None
    told: bool = Field(description="the daily summary said it was learned")
    removed_at: DateTime | None = None
    removed_by: Literal["owner", "check"] | None = None


class RecipeGap(BaseModel):
    id: str
    kind: str = Field(description="the request's kind: the tool it was done with (a code)")
    reason: Literal["no_skill", "needs_tool", "needs_source", "needs_key", "needs_egress"] = Field(
        description="no_skill: pisa had no skill for it; the others: what a recipe for it would need and "
        "pisa can't add itself (a tool, a source, a key, an egress): it stays a gap"
    )
    recipe: str | None = Field(default=None, description="the recipe drafted for it, or that failed")
    at: DateTime
    filled: bool = Field(description="a kept recipe answers it")


class ConsolidationChange(BaseModel):
    id: str
    night: str = Field(description="the night it was made (YYYY-MM-DD)")
    kind: Literal[
        "taste_kept", "exclusion_kept", "memory_merged", "recipe_drafted", "recipe_kept", "recipe_removed"
    ]
    ref: str = Field(description="the claim's id or the recipe's name")
    label: str | None = Field(
        default=None,
        description="what it changed, in words he can read (contract 2.15): a taste's or exclusion's own "
        f"text, a merge's kept taste or exclusion, a recipe's title; on one line, at most {LABEL_CHARS} "
        "characters (an ellipsis marks the cut). Null when nothing is left to name (he deleted it since)",
    )
    at: DateTime
    undone: bool


class Recipes(BaseModel):
    recipes: list[Recipe] = Field(description="newest first, every status")
    gaps: list[RecipeGap] = Field(description="newest first")
    changes: list[ConsolidationChange] = Field(description="the night's consolidation, newest first")


class RecipeExported(Recipe):
    text: str = Field(description="its whole SKILL.md, as stored")


class RunValue(BaseModel):
    """What a run keeps of one argument's value: codes only, never the value."""

    kinds: list[Literal["url", "host", "ip", "email", "key", "none"]]
    size: Literal["empty", "short", "medium", "long"]
    sha: str = Field(description="a keyed digest prefix (HMAC under this install's key), never the value")
    connectors: list[str] = Field(description="the connectors of pisa's own registry it names")


class RunCall(BaseModel):
    step: int
    tool: str
    result: Literal["done", "needs_yes", "error", "read"]
    ref: str | None = Field(default=None, description="the id its result named (a change's, an approval's)")
    args: dict[str, RunValue] = Field(description="by argument name")


class RunEvent(BaseModel):
    call: int = Field(description="the index of the call it points back to")
    kind: str
    at: AwareDatetime
    status: str = ""


class RunCheck(BaseModel):
    check: str
    codes: list[str] = Field(description="the codes it failed with (empty: it held)")


class RecipeRun(BaseModel):
    """A run of a recipe's steps through the normal turn path, as recorded: ids and codes only."""

    id: str
    recipe: str
    message_id: int | None = None
    dry: bool
    at: DateTime
    calls: list[RunCall]
    events: list[RunEvent]
    checks: list[RunCheck]
    judged_at: DateTime | None = None


class RecipesExport(BaseModel):
    """His recipes as data he can keep (contract 2.13; signed from 2.15): `POST /v1/data/export`, as `pisa
    data export recipes` gives them. Each recipe with its whole text, its runs (codes only), the gaps and the
    night's changes. A row that can't be read is left out and counted in `skipped`."""

    family: Literal["recipes"]
    generated_at: AwareDatetime
    recipes: list[RecipeExported] = Field(description="newest first, every status")
    skipped: int = Field(description="recipe rows left out because they could not be read")
    runs: list[RecipeRun] = Field(description="the recipes' runs, newest first: ids and codes only")
    gaps: list[RecipeGap] = Field(description="newest first")
    changes: list[ConsolidationChange] = Field(description="the night's consolidation, newest first")
