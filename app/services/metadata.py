import asyncio
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)
SONARR_METADATA_URL = "https://skyhook.sonarr.tv/v1/tvdb/shows/en"
_YEAR_IN_QUERY_RE = re.compile(r"(?:\s|\()(\d{4})(?:\)|$)")
_TRAILING_YEAR_RE = re.compile(r"\s*\(?\d{4}\)?\s*$")
_DISAMBIGUATED_TITLE_RE = re.compile(r"\((?:(?:19|20)\d{2}|US|UK|AU|CA|ES)\)\s*$", re.I)


@dataclass
class MediaMetadata:
    titles: list[str] = field(default_factory=list)
    localized_title: str | None = None
    original_title: str | None = None
    original_language: str | None = None
    year: str | None = None
    tmdb_id: str | None = None
    canonical_title: str | None = None
    air_dates: dict[int, dict[int, str]] = field(default_factory=dict)

    @property
    def shares_title(self) -> bool:
        """TVDB añade año o país («ONE PIECE (2023)», «Ghosts (US)») cuando existe otra serie homónima."""
        return bool(_DISAMBIGUATED_TITLE_RE.search(self.canonical_title or ""))


class MetadataClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        tmdb_api_key: str = "",
        cache_ttl: int = 3600,
        failure_cache_ttl: int = 30,
        cache_size: int = 512,
    ):
        self.client = client
        self.tmdb_api_key = tmdb_api_key
        self.cache_ttl = cache_ttl
        self.failure_cache_ttl = failure_cache_ttl
        self.cache_size = cache_size
        self._cache: OrderedDict[str, tuple[float, MediaMetadata]] = OrderedDict()

    async def titles(
        self,
        query: str | None,
        imdb_id: str | None = None,
        tmdb_id: str | None = None,
        tvdb_id: str | None = None,
        media_type: str | None = None,
    ) -> list[str]:
        return (await self.details(query, imdb_id, tmdb_id, tvdb_id, media_type)).titles

    @staticmethod
    def _normalize_imdb_id(imdb_id: str | None) -> str | None:
        if not imdb_id:
            return None
        cleaned = imdb_id.strip()
        if not cleaned:
            return None
        return f"tt{cleaned}" if cleaned.isdigit() else cleaned

    async def details(
        self,
        query: str | None,
        imdb_id: str | None = None,
        tmdb_id: str | None = None,
        tvdb_id: str | None = None,
        media_type: str | None = None,
    ) -> MediaMetadata:
        imdb_id = self._normalize_imdb_id(imdb_id)
        key = "|".join(str(v or "") for v in (query, imdb_id, tmdb_id, tvdb_id, media_type))
        cached = self._cache.get(key)
        now = time.monotonic()
        if cached and cached[0] > now:
            self._cache.move_to_end(key)
            return cached[1]
        self._cache.pop(key, None)

        found: list[str] = []
        tmdb = MediaMetadata()
        sonarr = MediaMetadata()
        tvmaze_titles: list[str] = []
        tvmaze_year: str | None = None
        had_error = False
        want_sonarr = media_type == "tv" and bool(tvdb_id)

        if self.tmdb_api_key and (imdb_id or tvdb_id) and want_sonarr:
            (tmdb, tmdb_failed), (tvmaze_titles, tvmaze_year, tvmaze_failed), (sonarr, _) = await asyncio.gather(
                self._tmdb_details(query, imdb_id, tmdb_id, media_type, tvdb_id),
                self._tvmaze_titles(imdb_id, tvdb_id),
                self._sonarr_details(tvdb_id or ""),
            )
            had_error = tmdb_failed or tvmaze_failed
            found.extend(tmdb.titles)
            found.extend(tvmaze_titles)
        elif self.tmdb_api_key and (imdb_id or tvdb_id):
            (tmdb, tmdb_failed), (tvmaze_titles, tvmaze_year, tvmaze_failed) = await asyncio.gather(
                self._tmdb_details(query, imdb_id, tmdb_id, media_type, tvdb_id),
                self._tvmaze_titles(imdb_id, tvdb_id),
            )
            had_error = tmdb_failed or tvmaze_failed
            found.extend(tmdb.titles)
            found.extend(tvmaze_titles)
        elif self.tmdb_api_key:
            tmdb, tmdb_failed = await self._tmdb_details(query, imdb_id, tmdb_id, media_type, tvdb_id)
            had_error = tmdb_failed
            found.extend(tmdb.titles)
        elif (imdb_id or tvdb_id) and want_sonarr:
            (tvmaze_titles, tvmaze_year, tvmaze_failed), (sonarr, _) = await asyncio.gather(
                self._tvmaze_titles(imdb_id, tvdb_id),
                self._sonarr_details(tvdb_id or ""),
            )
            had_error = tvmaze_failed
            found.extend(tvmaze_titles)
        elif imdb_id or tvdb_id:
            tvmaze_titles, tvmaze_year, tvmaze_failed = await self._tvmaze_titles(imdb_id, tvdb_id)
            had_error = tvmaze_failed
            found.extend(tvmaze_titles)

        # El título canónico de SkyHook se añade al final para mantener el título español
        # de TMDB primero al buscar en hubs hispanohablantes, sin volcar alias ruidosos.
        if sonarr.canonical_title:
            found.append(sonarr.canonical_title)
        if query:
            found.append(query)
        unique = list(dict.fromkeys(t.strip() for t in found if t and t.strip()))
        resolved_year = sonarr.year or tmdb.year or tvmaze_year
        canonical = sonarr.canonical_title or (
            tmdb.original_title if media_type == "tv" and tmdb.original_language == "en" else None
        )
        metadata = MediaMetadata(
            unique,
            tmdb.localized_title,
            tmdb.original_title,
            tmdb.original_language,
            resolved_year,
            tmdb.tmdb_id or tmdb_id,
            canonical,
            sonarr.air_dates,
        )
        ttl = self.failure_cache_ttl if had_error else self.cache_ttl
        if ttl > 0:
            self._cache[key] = (time.monotonic() + ttl, metadata)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
        return metadata

    async def _tmdb_titles(self, imdb_id: str | None, tmdb_id: str | None, media_type: str | None) -> list[str]:
        metadata, _ = await self._tmdb_details(None, imdb_id, tmdb_id, media_type)
        return metadata.titles

    async def _tmdb_details(
        self,
        query: str | None,
        imdb_id: str | None,
        tmdb_id: str | None,
        media_type: str | None,
        tvdb_id: str | None = None,
    ) -> tuple[MediaMetadata, bool]:
        try:
            kind = "tv" if media_type == "tv" else "movie"
            item_id = tmdb_id
            if not item_id and imdb_id:
                response = await self.client.get(
                    f"https://api.themoviedb.org/3/find/{imdb_id}",
                    params={"api_key": self.tmdb_api_key, "external_source": "imdb_id", "language": "es-ES"},
                )
                response.raise_for_status()
                payload = response.json()
                matches = payload.get("tv_results") if media_type == "tv" else payload.get("movie_results")
                matches = matches or payload.get("movie_results") or payload.get("tv_results") or []
                if matches:
                    item_id = str(matches[0]["id"])
                    kind = "tv" if payload.get("tv_results") and matches is payload.get("tv_results") else "movie"
            if not item_id and tvdb_id:
                response = await self.client.get(
                    f"https://api.themoviedb.org/3/find/{tvdb_id}",
                    params={"api_key": self.tmdb_api_key, "external_source": "tvdb_id", "language": "es-ES"},
                )
                response.raise_for_status()
                payload = response.json()
                matches = payload.get("tv_results") or []
                if matches:
                    item_id = str(matches[0]["id"])
                    kind = "tv"
            if not item_id and query:
                year_match = _YEAR_IN_QUERY_RE.search(query)
                search_query = _TRAILING_YEAR_RE.sub("", query).strip()
                params = {"api_key": self.tmdb_api_key, "query": search_query, "language": "es-ES"}
                if year_match:
                    params["year" if kind == "movie" else "first_air_date_year"] = year_match.group(1)
                search = await self.client.get(
                    f"https://api.themoviedb.org/3/search/{kind}",
                    params=params,
                )
                search.raise_for_status()
                matches = search.json().get("results", [])
                if matches:
                    item_id = str(matches[0]["id"])
            if not item_id:
                return MediaMetadata(), False
            response = await self.client.get(
                f"https://api.themoviedb.org/3/{kind}/{item_id}",
                params={"api_key": self.tmdb_api_key, "language": "es-ES", "append_to_response": "alternative_titles"},
            )
            response.raise_for_status()
            data = response.json()
            localized = data.get("title") or data.get("name")
            original = data.get("original_title") or data.get("original_name")
            titles = [localized, original]
            alternatives = data.get("alternative_titles", {}).get("titles", []) or data.get(
                "alternative_titles", {}
            ).get("results", [])
            titles.extend(
                (v.get("title") or v.get("name"))
                for v in alternatives
                if v.get("iso_3166_1") == "ES"
            )
            date_str = str(data.get("release_date") or data.get("first_air_date") or "")
            resolved_year = date_str[:4] if len(date_str) >= 4 and date_str[:4].isdigit() else None
            return (
                MediaMetadata(
                    [t for t in titles if t],
                    localized,
                    original,
                    data.get("original_language"),
                    resolved_year,
                    str(item_id),
                ),
                False,
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("No se pudieron obtener metadatos de TMDB: %s", exc)
            return MediaMetadata(), True

    async def _tvmaze_titles(self, imdb_id: str | None, tvdb_id: str | None) -> tuple[list[str], str | None, bool]:
        try:
            lookups: list[dict[str, str]] = []
            if imdb_id:
                lookups.append({"imdb": imdb_id})
            if tvdb_id:
                lookups.append({"thetvdb": tvdb_id})
            show = None
            for params in lookups:
                response = await self.client.get(
                    "https://api.tvmaze.com/lookup/shows", params=params, follow_redirects=True
                )
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                show = response.json()
                break
            if not show:
                return [], None, False
            titles = [show.get("name")]
            premiered = str(show.get("premiered") or "")
            year = premiered[:4] if len(premiered) >= 4 and premiered[:4].isdigit() else None
            if show.get("id"):
                aliases = await self.client.get(f"https://api.tvmaze.com/shows/{show['id']}/akas")
                aliases.raise_for_status()
                titles.extend(
                    a.get("name")
                    for a in aliases.json()
                    if (a.get("country") or {}).get("code") == "ES"
                )
            return [t for t in titles if t], year, False
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("No se pudieron obtener metadatos de TVMaze: %s", exc)
            return [], None, True

    async def _sonarr_details(self, tvdb_id: str) -> tuple[MediaMetadata, bool]:
        if not tvdb_id or not tvdb_id.strip().isdigit():
            return MediaMetadata(), False
        try:
            response = await self.client.get(f"{SONARR_METADATA_URL}/{tvdb_id.strip()}", timeout=5.0)
            if response.status_code == 404:
                return MediaMetadata(), False
            response.raise_for_status()
            show = response.json()
            if not isinstance(show, dict):
                return MediaMetadata(), False
            title = str(show.get("title") or "").strip() or None
            first_aired = str(show.get("firstAired") or "")
            year = first_aired[:4] if len(first_aired) >= 4 and first_aired[:4].isdigit() else None
            air_dates: dict[int, dict[int, str]] = {}
            for ep in show.get("episodes") or ():
                if not isinstance(ep, dict):
                    continue
                s_num = ep.get("seasonNumber")
                e_num = ep.get("episodeNumber")
                aired = str(ep.get("airDate") or "")[:10]
                if isinstance(s_num, int) and isinstance(e_num, int) and len(aired) == 10:
                    air_dates.setdefault(s_num, {})[e_num] = aired
            return (
                MediaMetadata(
                    titles=[title] if title else [],
                    year=year,
                    canonical_title=title,
                    air_dates=air_dates,
                ),
                False,
            )
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            logger.warning("No se pudieron obtener metadatos de Sonarr (SkyHook): %s", exc)
            return MediaMetadata(), True
