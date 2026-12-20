import asyncio
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)
_YEAR_IN_QUERY_RE = re.compile(r"(?:\s|\()(\d{4})(?:\)|$)")
_TRAILING_YEAR_RE = re.compile(r"\s*\(?\d{4}\)?\s*$")


def _year(value: object) -> int | None:
    text = str(value or "")[:4]
    return int(text) if len(text) == 4 and text.isdigit() else None


@dataclass
class MediaMetadata:
    titles: list[str] = field(default_factory=list)
    localized_title: str | None = None
    original_title: str | None = None
    original_language: str | None = None
    # Titulo canonico de la serie/pelicula (el que usan Sonarr/Radarr) y año de estreno.
    canonical_title: str | None = None
    year: int | None = None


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
        tvmaze = MediaMetadata()
        had_error = False
        if self.tmdb_api_key and (imdb_id or tvdb_id):
            (tmdb, tmdb_failed), (tvmaze, tvmaze_failed) = await asyncio.gather(
                self._tmdb_details(query, imdb_id, tmdb_id, media_type, tvdb_id),
                self._tvmaze_details(imdb_id, tvdb_id),
            )
            had_error = tmdb_failed or tvmaze_failed
            found.extend(tmdb.titles)
            found.extend(tvmaze.titles)
        elif self.tmdb_api_key:
            tmdb, tmdb_failed = await self._tmdb_details(query, imdb_id, tmdb_id, media_type)
            had_error = tmdb_failed
            found.extend(tmdb.titles)
        elif imdb_id or tvdb_id:
            tvmaze, tvmaze_failed = await self._tvmaze_details(imdb_id, tvdb_id)
            had_error = tvmaze_failed
            found.extend(tvmaze.titles)
        if query:
            found.append(query)
        unique = list(dict.fromkeys(t.strip() for t in found if t and t.strip()))
        # Titulo canonico = el que conoce Sonarr/Radarr: el ingles de TMDB (en-US) y, sin el, el de TVMaze
        # (que puede ser el original en otro idioma, p. ej. «Gènesi» para «Genesis»).
        canonical = tmdb.canonical_title or (tvmaze.canonical_title if media_type == "tv" else None)
        if not canonical and tmdb.original_language == "en":
            canonical = tmdb.original_title
        metadata = MediaMetadata(
            unique,
            tmdb.localized_title,
            tmdb.original_title,
            tmdb.original_language,
            canonical,
            tvmaze.year if media_type == "tv" and tvmaze.year else tmdb.year,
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
            external_id = imdb_id or (tvdb_id if not tmdb_id else None)
            if external_id:
                response = await self.client.get(
                    f"https://api.themoviedb.org/3/find/{external_id}",
                    params={
                        "api_key": self.tmdb_api_key,
                        "external_source": "imdb_id" if imdb_id else "tvdb_id",
                        "language": "es-ES",
                    },
                )
                response.raise_for_status()
                payload = response.json()
                matches = payload.get("tv_results") if media_type == "tv" else payload.get("movie_results")
                matches = matches or payload.get("movie_results") or payload.get("tv_results") or []
                if not matches:
                    return MediaMetadata(), False
                item_id = str(matches[0]["id"])
                kind = "tv" if payload.get("tv_results") and matches is payload.get("tv_results") else "movie"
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
                params={
                    "api_key": self.tmdb_api_key,
                    "language": "es-ES",
                    "append_to_response": "alternative_titles,translations",
                },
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
                (v.get("title") or v.get("name")) for v in alternatives if v.get("iso_3166_1") in {None, "ES"}
            )
            english = original if data.get("original_language") == "en" else None
            for translation in data.get("translations", {}).get("translations", []) or []:
                if translation.get("iso_639_1") == "en" and translation.get("iso_3166_1") in {"US", "GB"}:
                    name = (translation.get("data") or {}).get("title") or (translation.get("data") or {}).get("name")
                    if name:
                        english = name
                        if translation.get("iso_3166_1") == "US":
                            break
            return (
                MediaMetadata(
                    [t for t in titles if t],
                    localized,
                    original,
                    data.get("original_language"),
                    canonical_title=english,
                    year=_year(data.get("release_date") or data.get("first_air_date")),
                ),
                False,
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("No se pudieron obtener metadatos de TMDB: %s", exc)
            return MediaMetadata(), True

    async def _tvmaze_details(self, imdb_id: str | None, tvdb_id: str | None) -> tuple[MediaMetadata, bool]:
        try:
            params = {"imdb" if imdb_id else "thetvdb": imdb_id or tvdb_id}
            response = await self.client.get(
                "https://api.tvmaze.com/lookup/shows", params=params, follow_redirects=True
            )
            if response.status_code == 404:
                return MediaMetadata(), False
            response.raise_for_status()
            show = response.json()
            titles = [show.get("name")]
            if show.get("id"):
                aliases = await self.client.get(f"https://api.tvmaze.com/shows/{show['id']}/akas")
                aliases.raise_for_status()
                titles.extend(
                    a.get("name")
                    for a in aliases.json()
                    if not a.get("country") or a.get("country", {}).get("code") == "ES"
                )
            return (
                MediaMetadata(
                    [t for t in titles if t],
                    canonical_title=show.get("name") or None,
                    year=_year(show.get("premiered")),
                ),
                False,
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("No se pudieron obtener metadatos de TVMaze: %s", exc)
            return MediaMetadata(), True
