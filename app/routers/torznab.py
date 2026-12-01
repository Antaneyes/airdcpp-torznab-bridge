from fastapi import APIRouter, Request, Response

from app.core.security import is_valid_api_key
from app.models import SearchResult
from app.services.airdcpp import AirDCError
from app.utils.xml import caps_xml, error_xml, feed_xml

router = APIRouter()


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
    season: str | None = None,
    ep: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
    apikey: str = "",
) -> Response:
    settings = request.app.state.settings
    if not is_valid_api_key(apikey, settings):
        return Response(error_xml(100, "API key inválida"), status_code=401, media_type="application/xml")
    if t == "caps":
        return Response(caps_xml(), media_type="application/xml")
    if t not in {"search", "tvsearch", "movie", "movie-search"}:
        return Response(error_xml(200, "Operación no soportada"), status_code=400, media_type="application/xml")
    parsed_season, season_ok = _parse_optional_non_negative_int(season)
    parsed_ep, ep_ok = _parse_optional_non_negative_int(ep)
    parsed_limit, limit_ok = _parse_optional_non_negative_int(limit)
    parsed_offset, offset_ok = _parse_optional_non_negative_int(offset)
    if not all((season_ok, ep_ok, limit_ok, offset_ok)):
        return Response(error_xml(201, "Parámetro numérico inválido"), status_code=400, media_type="application/xml")
    effective_cat = cat or ("5000" if t == "tvsearch" or parsed_season is not None else "2000")
    if not any((q, imdbid, tmdbid, tvdbid)):
        validation = SearchResult(
            release_id="0" * 40,
            name="[AirDC++ Bridge] Resultado de validación (no descargar)",
            size=1,
            item_type="validation",
        )
        base_url = settings.public_url or str(request.base_url).rstrip("/")
        xml = feed_xml([validation], base_url, apikey, effective_cat, parsed_season, parsed_ep)
        return Response(xml, media_type="application/xml")
    try:
        results = await request.app.state.search_service.search(
            q, effective_cat, imdbid, tmdbid, tvdbid, parsed_season, parsed_ep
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
        return Response(error_xml(900, str(exc)), status_code=503, media_type="application/xml")
