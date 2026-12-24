import logging
import urllib.parse

from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse

from app import __version__
from app.core.security import is_valid_api_key, validate_api_key
from app.services.airdcpp import AirDCError
from app.utils.xml import COMPAT_TRACKER, error_xml

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/browse/{release_id}")
async def browse_release(release_id: str, request: Request) -> Response:
    validate_api_key(request, request.app.state.settings)
    release = await request.app.state.repository.get_release(release_id.strip().lower())
    if not release:
        return Response("El resultado ha caducado o no existe", status_code=404)
    try:
        location = await request.app.state.airdcpp.open_filelist_location(release)
    except AirDCError as exc:
        logger.warning("Error al abrir ubicación en AirDC++ para %s: %s", release_id, exc)
        return Response(str(exc), status_code=502)
    return RedirectResponse(location, status_code=302)


@router.get("/health")
@router.get("/health/live")
async def live(request: Request) -> dict:
    return {"status": "ok", "version": __version__, "hashes": await request.app.state.repository.count_hashes()}


@router.get("/health/ready")
async def ready(request: Request) -> Response:
    ok = await request.app.state.airdcpp.ready()
    if not ok:
        logger.warning("Healthcheck /health/ready fallido: AirDC++ no disponible")
    return Response(
        content='{"status":"ready"}' if ok else '{"status":"unavailable"}',
        status_code=200 if ok else 503,
        media_type="application/json",
    )


@router.get("/health/rss")
async def rss_health(request: Request) -> dict[str, object]:
    return await request.app.state.rss_service.status()


@router.post("/rss/sync")
async def rss_sync_now(request: Request) -> dict[str, object]:
    validate_api_key(request, request.app.state.settings)
    if not request.app.state.settings.rss_enabled:
        return {"enabled": False, "targets": 0, "removed": 0}
    total, removed = await request.app.state.rss_service.sync_arr_wanted()
    return {"enabled": True, "targets": total, "removed": removed}


@router.post("/rss/check")
async def rss_check_now(request: Request, target_key: str | None = None) -> dict[str, object]:
    validate_api_key(request, request.app.state.settings)
    if not request.app.state.settings.rss_enabled:
        return {"enabled": False, "checked": None, "new_hits": 0}
    item, new_hits = await request.app.state.rss_service.check_one_due_item(target_key=target_key)
    return {
        "enabled": True,
        "checked": item.target_key if item else None,
        "new_hits": new_hits,
    }


@router.get("/download/{release_id}")
@router.get("/download/{release_id}.torrent")
async def download_redirect(request: Request, release_id: str, name: str = "", apikey: str = "") -> Response:
    release_id = release_id.strip().lower()
    if release_id.endswith(".torrent"):
        release_id = release_id[:-8]
    settings = request.app.state.settings
    if not is_valid_api_key(apikey, settings):
        logger.warning("Descarga .torrent rechazada: API key inválida")
        return Response(error_xml(100, "API key inválida"), status_code=401, media_type="application/xml")
    release = await request.app.state.repository.get_release(release_id)
    if not release:
        logger.warning("Descarga .torrent: release %s caducado o desconocido", release_id)
        return Response("Resultado caducado o desconocido", status_code=404)
    display_name = name or release.name
    tracker = urllib.parse.quote(COMPAT_TRACKER, safe="")
    magnet = f"magnet:?xt=urn:btih:{release_id}&dn={urllib.parse.quote(display_name, safe='')}&tr={tracker}"
    return Response(status_code=302, headers={"Location": magnet})
