import logging

from fastapi import APIRouter, Request, Response

from app.core.security import is_valid_api_key
from app.models import SearchResult
from app.services.airdcpp import AirDCError
from app.utils.xml import caps_xml, error_xml, feed_xml, result_category, rss_feed_xml

router = APIRouter()
logger = logging.getLogger(__name__)
_VALIDATION_PUB_DATE = 1704067200  # 2024-01-01T00:00:00Z fijo para no alterar RSS Sync


def _rss_category_families(t: str, cat: str | None, parsed_season: int | None, music_enabled: bool) -> list[str]:
    if parsed_season is not None or t == "tvsearch":
        return ["5000"]
    if t in {"music", "audio"}:
        return ["3000"] if music_enabled else []
    if t in {"movie", "movie-search"}:
        return ["2000"]
    if cat:
        families: list[str] = []
        for raw in cat.split(","):
            token = raw.strip()
            if not token:
                continue
            fam = result_category(token)
            if fam == "3000" and not music_enabled:
                continue
            if fam not in families:
                families.append(fam)
        if families:
            return families
    # t=search sin cat explícito (p. ej. Prowlarr/agregadores): devolver todas las familias activas.
    return ["2000", "5000", "3000"] if music_enabled else ["2000", "5000"]


def _parse_optional_non_negative_int(value: str | None) -> tuple[int | None, bool]:
    if value is None or not value.strip():
        return None, True
    try:
        parsed = int(value.strip())
    except ValueError:
        return None, False
    return (parsed, True) if parsed >= 0 else (None, False)


@router.get("/api")
@router.get("/torznab")
@router.get("/torznab/api")
async def torznab(
    request: Request,
    t: str,
    q: str | None = None,
    cat: str | None = None,
    imdbid: str | None = None,
    tmdbid: str | None = None,
    tvdbid: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    season: str | None = None,
    ep: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
    apikey: str = "",
) -> Response:
    settings = request.app.state.settings
    if not is_valid_api_key(apikey, settings):
        logger.warning("Torznab rechazado: API key inválida (t=%s)", t)
        return Response(error_xml(100, "API key inválida"), status_code=401, media_type="application/xml")
    if t == "caps":
        return Response(caps_xml(settings.music_enabled), media_type="application/xml")
    # Con la música desactivada, t=music sigue siendo una operación no soportada (como antes).
    music_request = settings.music_enabled and t in {"music", "audio"}
    if not music_request and t not in {"search", "tvsearch", "movie", "movie-search"}:
        return Response(error_xml(200, "Operación no soportada"), status_code=400, media_type="application/xml")
    parsed_season, season_ok = _parse_optional_non_negative_int(season)
    parsed_ep, ep_ok = _parse_optional_non_negative_int(ep)
    parsed_limit, limit_ok = _parse_optional_non_negative_int(limit)
    parsed_offset, offset_ok = _parse_optional_non_negative_int(offset)
    if not all((season_ok, ep_ok, limit_ok, offset_ok)):
        return Response(error_xml(201, "Parámetro numérico inválido"), status_code=400, media_type="application/xml")
    if music_request:
        effective_cat = cat or "3000"
    else:
        effective_cat = cat or ("5000" if t == "tvsearch" or parsed_season is not None else "2000")
    # t=search con categoría de audio (p. ej. Lidarr sin "music-search" en caps) también es música.
    is_music = settings.music_enabled and (music_request or result_category(effective_cat) == "3000")
    if not any((q, imdbid, tmdbid, tvdbid, artist if is_music else None, album if is_music else None)):
        base_url = settings.public_url or str(request.base_url).rstrip("/")
        start = parsed_offset or 0
        page_limit = min(parsed_limit, 1000) if parsed_limit is not None else 100
        if settings.rss_enabled:
            cat_families = _rss_category_families(t, cat, parsed_season, settings.music_enabled)
            rss_items, total = await request.app.state.repository.list_rss_items(cat_families, start, page_limit)
            if rss_items or start > 0:
                xml = rss_feed_xml(
                    rss_items,
                    base_url,
                    apikey,
                    offset=start,
                    total=total,
                    browse_enabled=bool(settings.airdcpp_web_url),
                )
                return Response(xml, media_type="application/xml")
        validation = SearchResult(
            release_id="0" * 40,
            name="[AirDC++ Bridge] Resultado de validación (no descargar)",
            size=1,
            item_type="validation",
            published_at=_VALIDATION_PUB_DATE,
        )
        xml = feed_xml([validation], base_url, apikey, effective_cat, parsed_season, parsed_ep)
        return Response(xml, media_type="application/xml")
    try:
        if is_music:
            results = await request.app.state.music_service.search(q, artist, album)
        elif result_category(effective_cat) == "3000":
            results = []
        else:
            results = await request.app.state.search_service.search(
                q, effective_cat, imdbid, tmdbid, tvdbid, parsed_season, parsed_ep
            )
        if settings.rss_enabled and hasattr(request.app.state, "rss_service"):
            media_type = (
                "music"
                if is_music
                else ("tv" if parsed_season is not None or result_category(effective_cat) == "5000" else "movie")
            )
            await request.app.state.rss_service.record_passive_search(
                media_type=media_type,
                category=result_category(effective_cat, parsed_season),
                query=q,
                imdb_id=imdbid,
                tmdb_id=tmdbid,
                tvdb_id=tvdbid,
                season=parsed_season,
                episode=parsed_ep,
                artist=artist if is_music else None,
                album=album if is_music else None,
                release_ids=[r.release_id for r in results],
            )
        start = parsed_offset or 0
        if parsed_limit is not None:
            results = results[start : start + min(parsed_limit, 1000)]
        elif start:
            results = results[start:]
        base_url = settings.public_url or str(request.base_url).rstrip("/")
        xml = feed_xml(
            results,
            base_url,
            apikey,
            effective_cat,
            parsed_season,
            parsed_ep,
            imdbid,
            tmdbid,
            tvdbid,
            bool(settings.airdcpp_web_url),
        )
        return Response(xml, media_type="application/xml")
    except AirDCError as exc:
        logger.error("Error de AirDC++ en búsqueda Torznab (t=%s): %s", t, exc)
        return Response(error_xml(900, str(exc)), status_code=503, media_type="application/xml")
