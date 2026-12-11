"""`GET /v1/app/config`: what a paired device needs to run its own side. Today the Maps key the iOS app draws
its map with (D-183): the operator's PISA_GOOGLE_MAPS_IOS_KEY, restricted to the app's bundle id in Google
Cloud. A device that isn't paired gets 401 and no key. The key is never logged: nothing here writes it."""

from typing import Any

from fastapi import APIRouter

from pisa.api import schemas
from pisa.api.deps import DeviceDep, RuntimeDep
from pisa.api.rest import ERROR_RESPONSES

router = APIRouter(prefix="/v1/app", tags=["app"], responses=ERROR_RESPONSES)


@router.get("/config", response_model=schemas.AppConfig)
async def app_config(_: DeviceDep, runtime: RuntimeDep) -> dict[str, Any]:
    """Read once at pairing, on the first authenticated call, and again at each app start, so a rotated key
    reaches the app."""
    key = runtime.settings.google_maps_ios_key
    return {"maps": {"provider": "google", "ios_key": key.get_secret_value() if key else None}}
