import logging
import time
import urllib.parse

from fastapi import APIRouter, Request, Response

from app.core.logging import format_size
from app.core.security import valid_login
from app.models import DownloadRecord, DownloadState
from app.services.airdcpp import AirDCError

router = APIRouter(prefix="/api/v2")
logger = logging.getLogger(__name__)


def _categories(request: Request) -> tuple[str, ...]:
    return request.app.state.settings.categories


def _authorized(request: Request) -> bool:
    settings = request.app.state.settings
    return (
        settings.allow_insecure
        or settings.testing
        or request.app.state.sessions.is_valid(request.cookies.get("SID"))
    )


def _auth_error() -> Response:
    return Response("Forbidden", status_code=403, media_type="text/plain")


@router.post("/auth/login")
@router.post("/auth/login/")
async def login(request: Request) -> Response:
    form = await request.form()
    settings = request.app.state.settings
    username = str(form.get("username", ""))
    valid = valid_login(username, str(form.get("password", "")), settings)
    response = Response("Ok." if valid else "Fails.", status_code=200, media_type="text/plain")
    if valid:
        sid = request.app.state.sessions.create()
        response.set_cookie("SID", sid, httponly=True, samesite="strict", path="/")
        logger.debug("Login qBittorrent correcto (usuario=%r)", username)
    else:
        logger.warning("Login qBittorrent rechazado (usuario=%r)", username)
    return response


@router.post("/auth/logout")
async def logout(request: Request) -> Response:
    request.app.state.sessions.revoke(request.cookies.get("SID"))
    response = Response("Ok.", media_type="text/plain")
    response.delete_cookie("SID", path="/")
    return response


@router.get("/app/version")
async def app_version(request: Request) -> Response:
    return _auth_error() if not _authorized(request) else Response("v4.3.9", media_type="text/plain")


@router.get("/app/webapiVersion")
@router.get("/app/webApiVersion")
async def api_version(request: Request) -> Response:
    return _auth_error() if not _authorized(request) else Response("2.8.2", media_type="text/plain")


@router.get("/app/preferences")
async def preferences(request: Request):
    if not _authorized(request):
        return _auth_error()
    return {"save_path": request.app.state.settings.save_path, "listen_port": 8000, "queueing_enabled": True}


@router.get("/torrents/categories")
async def categories(request: Request):
    if not _authorized(request):
        return _auth_error()
    path = request.app.state.settings.save_path
    return {name: {"name": name, "savePath": path} for name in _categories(request)}


async def _refresh(request: Request, category: str | None = None) -> list[DownloadRecord]:
    repository = request.app.state.repository
    records = await repository.list_downloads(category)
    bundles = await request.app.state.airdcpp.bundles()
    by_id = {str(b.get("id")): b for b in bundles}
    refreshed: list[DownloadRecord] = []
    updated: list[DownloadRecord] = []
    for record in records:
        prev_state = record.state
        before = (
            record.size,
            record.downloaded,
            record.progress,
            record.speed,
            record.eta,
            record.name,
            record.state,
            record.completed_on,
        )
        bundle = by_id.get(record.bundle_id or "")
        if bundle:
            size = int(float(bundle.get("size", record.size)))
            downloaded = int(float(bundle.get("downloaded_bytes", 0)))
            progress = downloaded / size if size else 0
            # AirDC++ marca "completed" cuando todos los ficheros están en su destino y
            # han pasado la validación. Con el progreso solo (antes >= 0.999) un bundle
            # grande se daba por terminado con decenas de MB pendientes.
            status = bundle.get("status")
            if isinstance(status, dict) and "completed" in status:
                completed = bool(status.get("completed"))
            else:
                completed = progress >= 1.0
            record.size = size
            record.downloaded = downloaded
            record.progress = 1.0 if completed else min(0.999, progress)
            record.speed = int(float(bundle.get("speed", 0)))
            record.eta = int(float(bundle.get("seconds_left", 8640000)))
            record.name = str(bundle.get("name", record.name))
            if completed:
                record.state = DownloadState.COMPLETED
                record.progress = 1.0
                record.downloaded = size
                record.completed_on = int(bundle.get("time_finished") or record.completed_on or time.time())
            elif progress > 0:
                record.state = DownloadState.DOWNLOADING
        elif (
            record.bundle_id
            and len(bundles) < 1000
            and record.state in {DownloadState.QUEUED, DownloadState.DOWNLOADING}
        ):
            record.state = DownloadState.FAILED
            record.speed = 0
        after = (
            record.size,
            record.downloaded,
            record.progress,
            record.speed,
            record.eta,
            record.name,
            record.state,
            record.completed_on,
        )
        if after != before:
            updated.append(record)
            if prev_state != DownloadState.COMPLETED and record.state == DownloadState.COMPLETED:
                logger.info(
                    "Descarga completada | cat=%s | %r (%s)",
                    record.category,
                    record.name,
                    format_size(record.size),
                )
            elif prev_state != DownloadState.FAILED and record.state == DownloadState.FAILED:
                logger.warning(
                    "Descarga fallida o ausente en AirDC++ | cat=%s | %r | bundle=%s",
                    record.category,
                    record.name,
                    record.bundle_id,
                )
        refreshed.append(record)
    await repository.save_downloads(updated)
    return refreshed


def _qbit_item(record: DownloadRecord, save_path: str, ratio: float, seeding: bool = False) -> dict:
    completed = record.state == DownloadState.COMPLETED
    if completed:
        # Radarr/Sonarr/Lidarr solo mueven los ficheros (en vez de copiarlos) y retiran
        # la descarga si está detenida ("pausedUP") y ha alcanzado su límite de ratio.
        # "uploading" (sembrando) les obliga a copiar y a dejarla en la cola para siempre.
        state = "uploading" if seeding else "pausedUP"
    elif record.state == DownloadState.FAILED:
        state = "error"
    elif record.progress > 0:
        state = "downloading"
    else:
        state = "stalledDL"
    uploaded = int(record.size * ratio) if completed else 0
    return {
        "hash": record.download_id,
        "name": record.name,
        "size": record.size,
        "progress": record.progress,
        "dlspeed": record.speed,
        "upspeed": 0,
        "eta": 0 if completed else record.eta,
        "state": state,
        "amount_left": max(0, record.size - record.downloaded),
        "completed": record.downloaded,
        "save_path": save_path,
        "content_path": f"{save_path.rstrip('/')}/{record.name}",
        "category": record.category,
        "tags": "",
        "num_seeds": 0,
        "num_leechs": 0,
        "added_on": record.added_on,
        "completion_on": record.completed_on,
        "downloaded": record.downloaded,
        "uploaded": uploaded,
        "ratio": ratio if completed else 0.0,
        # -2 = límite global, -1 = sin límite. Al terminar, el límite por descarga es el
        # propio ratio virtual (o seeding_time_limit=0 si COMPLETED_RATIO=0): Arr lo da
        # por alcanzado sin depender de las preferencias globales.
        "ratio_limit": (-1 if seeding or ratio <= 0 else ratio) if completed else -2,
        "seeding_time_limit": (0 if not seeding and ratio <= 0 else -1) if completed else -2,
        "inactive_seeding_time_limit": -1 if completed else -2,
        "seeding_time": 0,
    }


@router.get("/torrents/info")
async def torrent_info(request: Request, category: str | None = None, hashes: str | None = None):
    if not _authorized(request):
        return _auth_error()
    try:
        records = await _refresh(request, category)
    except AirDCError as exc:
        logger.warning("Error al consultar descargas en AirDC++: %s", exc)
        return Response(str(exc), status_code=502, media_type="text/plain")
    if hashes:
        wanted = {item.strip().lower() for item in hashes.split("|") if item.strip()}
        records = [record for record in records if record.download_id in wanted]
    settings = request.app.state.settings
    return [
        _qbit_item(record, settings.save_path, settings.completed_ratio, settings.completed_seeding)
        for record in records
    ]


@router.get("/sync/maindata")
async def main_data(request: Request, category: str | None = None):
    result = await torrent_info(request, category)
    if isinstance(result, Response):
        return result
    path = request.app.state.settings.save_path
    return {
        "full_update": True,
        "torrents": {item["hash"]: item for item in result},
        "categories": {name: {"name": name, "savePath": path} for name in _categories(request)},
        "server_state": {"free_space_on_disk": -1},
    }


@router.get("/torrents/properties")
async def torrent_properties(request: Request, hash: str):
    if not _authorized(request):
        return _auth_error()
    record = await request.app.state.repository.get_download(hash.strip().lower())
    if not record:
        return Response("Not found", status_code=404)
    return {
        "save_path": request.app.state.settings.save_path,
        "creation_date": record.added_on,
        "completion_date": record.completed_on,
        "total_size": record.size,
        "piece_size": 0,
        "is_seed": record.state == DownloadState.COMPLETED,
    }


@router.get("/torrents/files")
async def torrent_files(request: Request, hash: str):
    if not _authorized(request):
        return _auth_error()
    record = await request.app.state.repository.get_download(hash.strip().lower())
    if not record:
        return []
    return [
        {
            "index": 0,
            "name": record.name,
            "size": record.size,
            "progress": record.progress,
            "priority": 1,
            "is_seed": record.state == DownloadState.COMPLETED,
            "piece_range": [0, 0],
            "availability": 1.0 if record.state == DownloadState.COMPLETED else 0.0,
        }
    ]


@router.post("/torrents/add")
async def torrent_add(request: Request) -> Response:
    if not _authorized(request):
        return _auth_error()
    form = await request.form()
    urls = str(form.get("urls", ""))
    category = str(form.get("category") or "sonarr").lower()
    if category not in _categories(request):
        return Response("Categoría no soportada", status_code=400)
    if not urls:
        return Response("Solo se admiten magnet URLs", status_code=400)
    success = False
    for url in urls.splitlines():
        parsed = urllib.parse.urlparse(url.strip())
        params = urllib.parse.parse_qs(parsed.query)
        xt = params.get("xt", [""])[0]
        release_id = xt.rsplit(":", 1)[-1].strip().lower()
        release = await request.app.state.repository.get_release(release_id)
        if not release:
            logger.warning("torrents/add: release %s no encontrado", release_id)
            continue
        try:
            bundle_id = await request.app.state.airdcpp.download(release)
            await request.app.state.repository.save_download(
                DownloadRecord(
                    download_id=release_id,
                    release_id=release_id,
                    bundle_id=bundle_id,
                    category=category,
                    name=release.name,
                    size=release.size,
                    added_on=int(time.time()),
                )
            )
            if hasattr(request.app.state, "rss_service"):
                await request.app.state.rss_service.on_release_grabbed(release_id)
            else:
                await request.app.state.repository.remove_passive_by_release(release_id)
            logger.info(
                "Descarga iniciada | cat=%s | %r (%s) | bundle=%s",
                category,
                release.name,
                format_size(release.size),
                bundle_id,
            )
            success = True
        except AirDCError as exc:
            logger.warning("No se pudo iniciar la descarga %s (%s): %s", release_id, release.name, exc)
            continue
    return Response("Ok." if success else "Fallo.", status_code=200 if success else 502, media_type="text/plain")


@router.post("/torrents/delete")
async def torrent_delete(request: Request) -> Response:
    if not _authorized(request):
        return _auth_error()
    form = await request.form()
    hashes = str(form.get("hashes", ""))
    delete_files = str(form.get("deleteFiles", "false")).lower() == "true"
    for raw_id in hashes.split("|"):
        download_id = raw_id.strip().lower()
        if not download_id:
            continue
        record = await request.app.state.repository.get_download(download_id)
        if not record:
            continue
        if record.bundle_id:
            try:
                await request.app.state.airdcpp.remove_bundle(record.bundle_id, delete_files)
            except AirDCError as exc:
                logger.warning("Error al eliminar bundle %s (%r): %s", record.bundle_id, record.name, exc)
                return Response(str(exc), status_code=502)
        await request.app.state.repository.mark_removed(download_id)
        logger.info(
            "Descarga eliminada | cat=%s | %r (delete_files=%s)",
            record.category,
            record.name,
            delete_files,
        )
    return Response("Ok.", media_type="text/plain")


@router.post("/torrents/setCategory")
async def set_category(request: Request) -> Response:
    if not _authorized(request):
        return _auth_error()
    form = await request.form()
    category = str(form.get("category", "")).strip().lower()
    if category not in _categories(request):
        return Response("Categoría no soportada", status_code=400)
    for raw_id in str(form.get("hashes", "")).split("|"):
        download_id = raw_id.strip().lower()
        if download_id:
            await request.app.state.repository.update_category(download_id, category)
    return Response("Ok.", media_type="text/plain")


@router.post("/torrents/setShareLimits")
@router.post("/torrents/topPrio")
@router.post("/torrents/setForceStart")
async def accepted_noop(request: Request) -> Response:
    return _auth_error() if not _authorized(request) else Response("Ok.", media_type="text/plain")


@router.post("/torrents/createCategory")
async def create_category(request: Request) -> Response:
    if not _authorized(request):
        return _auth_error()
    form = await request.form()
    category = str(form.get("category", "")).strip().lower()
    if category not in _categories(request):
        return Response("Categoría no soportada", status_code=400)
    return Response("Ok.", media_type="text/plain")
