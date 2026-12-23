"""A drawing read again by its id (contract 2.16): the MCP Apps view the talk showed, for any of his paired
devices (a space's `drawing` block holds only the id)."""

from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from pisa.api.deps import DeviceDep, RuntimeDep
from pisa.api.rest import ERROR_RESPONSES
from pisa.services import drawings

router = APIRouter(prefix="/v1", tags=["drawings"], responses=ERROR_RESPONSES)


class DrawingMeta(BaseModel):
    title: str
    summary: str
    fallbackText: str
    bundle: list[str] = Field(description="the bundled libraries the page loads, `<name>@<version>`")
    kind: Literal["flow", "schema", "chart", "comparison", "timeline", "explorer", "other"]
    basis: Literal["data", "knowledge"]
    focus: Literal["take", "offer", "quiet"]


class DrawingView(BaseModel):
    """Contract 2's `$defs/McpAppActivity`: the sealed page as the server checked it, and its data."""

    resourceUri: str = Field(description="`ui://pisa/drawing/<drawing_id>`")
    mimeType: Literal["text/html;profile=mcp-app"]
    html: str
    toolInput: dict[str, Any] = Field(description="what the view receives in `ui/notifications/tool-input`")
    csp: dict[str, Any] = Field(description="always empty")
    permissions: dict[str, Any] = Field(description="always empty")
    pisa: DrawingMeta


@router.get("/drawings/{drawing_id}", response_model=DrawingView)
async def get_drawing(drawing_id: str, _: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """Contract 2.16: a drawing pisa showed, as its MCP Apps view; any of his paired devices reads it. 404
    `not_found` once it is pruned or erased (it is kept nowhere else)."""
    return await drawings.view(runtime.pool, drawing_id)
