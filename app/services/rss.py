"""RSS Virtual impulsado por demanda para Radarr/Sonarr/Lidarr sobre AirDC++.

Combina dos modos (ambos 100 % opt-in vía ``RSS_ENABLED=true``):

1. **Modo sincronizado con *arr** (``RSS_ARR_INSTANCES``): consulta periódicamente
   las listas *Wanted/Missing* ya estrenadas/emitidas de Radarr, Sonarr y Lidarr,
   deduplica objetivos entre instancias (p. ej. Radarr + Radarr-4K) y agrupa
   temporadas completas para minimizar búsquedas en el hub.
2. **Modo pasivo (Zero-Config)**: si no hay instancias *arr configuradas para un
   tipo de medio, recuerda automáticamente las búsquedas sin descarga y las
   reintenta con backoff exponencial hasta que expira su TTL.

Un worker en segundo plano respeta estrictamente el presupuesto horario/diario,
cede ante búsquedas interactivas, aplica jitter aleatorio y usa caché persistente
de carpetas inspeccionadas para no reabrir listas parciales innecesariamente.
Los hallazgos nuevos se publican en ``rss_items`` con ``discovered_at`` como
``<pubDate>`` para que *arr los recoja en su RSS Sync nativo.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections import OrderedDict
from datetime import UTC, datetime

import httpx

from app.config import Settings
from app.models import WatchlistItem
from app.services.airdcpp import AirDCClient, AirDCError
from app.services.database import Repository
from app.services.music import MusicSearchService
from app.services.search import SearchService
from app.utils.text import normalize_text

logger = logging.getLogger(__name__)

_INTERACTIVE_COOLDOWN_SECONDS = 45.0
_SEASON_GROUP_THRESHOLD = 3
_ONGOING_SEASON_EPISODE_CAP = 8
_MAX_RSS_RESULTS_PER_TARGET = 8


def _parse_iso_timestamp(value: str | None) -> int:
    if not value or not isinstance(value, str):
        return 0
    raw = value.strip()
    if not raw:
        return 0
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0, int(dt.timestamp()))


def build_target_key(
    media_type: str,
    *,
    title: str | None = None,
    year: str | None = None,
    imdb_id: str | None = None,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    season: int | None = None,
    episode: int | None = None,
    artist: str | None = None,
    album: str | None = None,
) -> str:
    if media_type == "music":
        return f"music:{normalize_text(artist or '')}:{normalize_text(album or title or '')}"
    if media_type == "tv":
        if tvdb_id and str(tvdb_id).strip():
            base = f"tv:tvdb:{str(tvdb_id).strip()}"
        elif tmdb_id and str(tmdb_id).strip():
            base = f"tv:tmdb:{str(tmdb_id).strip()}"
        elif imdb_id and str(imdb_id).strip():
            clean_imdb = imdb_id.strip().lower()
            base = f"tv:imdb:{clean_imdb if clean_imdb.startswith('tt') else f'tt{clean_imdb}'}"
        else:
            base = f"tv:q:{normalize_text(title or '')}"
        if season is not None and episode is not None:
            return f"{base}:s{season:02d}e{episode:02d}"
        if season is not None:
            return f"{base}:s{season:02d}"
        return base
    # movie
    if tmdb_id and str(tmdb_id).strip():
        return f"movie:tmdb:{str(tmdb_id).strip()}"
    if imdb_id and str(imdb_id).strip():
        clean_imdb = imdb_id.strip().lower()
        return f"movie:imdb:{clean_imdb if clean_imdb.startswith('tt') else f'tt{clean_imdb}'}"
    return f"movie:q:{normalize_text(title or '')}:{year or ''}"


def compute_next_check(
    item: WatchlistItem,
    now: int,
    *,
    had_new_hit: bool,
    min_missing_age_hours: float = 0.0,
    jitter: float = 1.0,
) -> int:
    """Calcula el siguiente instante de comprobación con backoff exponencial seguro para el hub."""
    if had_new_hit:
        # Dar margen de 24h a *arr para recogerlo por RSS Sync, descargarlo e importarlo.
        return now + int(24 * 3600 * jitter)

    if item.released_at > 0 and min_missing_age_hours > 0:
        grace_until = item.released_at + int(min_missing_age_hours * 3600)
        if grace_until > now:
            return grace_until

    if item.released_at == 0 and item.source == "arr":
        # Películas solo en cines o sin fecha digital conocida: cadencia lenta para no gastar búsquedas.
        base_delay = 4 * 86400 if item.check_count <= 8 else 7 * 86400
        return now + int(base_delay * jitter)

    ref_time = item.released_at if item.released_at > 0 else (item.created_at or now)
    age_seconds = max(0, now - ref_time)
    checks = item.check_count

    if age_seconds < 7 * 86400 and checks <= 4:
        base_delay = 4 * 3600
    elif age_seconds < 30 * 86400 and checks <= 8:
        base_delay = 18 * 3600
    elif checks <= 14:
        base_delay = 4 * 86400
    else:
        base_delay = 7 * 86400
    return now + int(base_delay * jitter)


class VirtualRssService:
    def __init__(
        self,
        http: httpx.AsyncClient,
        airdcpp: AirDCClient,
        search_service: SearchService,
        music_service: MusicSearchService,
        repository: Repository,
        settings: Settings,
    ):
        self.http = http
        self.airdcpp = airdcpp
        self.search_service = search_service
        self.music_service = music_service
        self.repository = repository
        self.settings = settings
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._check_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._last_sync_at: float = 0.0
        self._last_prune_at: float = 0.0
        self._last_synced_count: int | None = None
        self._configured_media_types: set[str] = self._detect_configured_media_types()
        # Mapa acotado release_id -> target_key para limpiar watchlist pasiva tras grab interactivo.
        self._recent_passive_releases: OrderedDict[str, str] = OrderedDict()
        # Evita duplicar la entrada pasiva cuando *arr lanza búsqueda por ID y 1-2s después fallback por texto.
        self._recent_passive_id_searches: dict[tuple[str, int | None, int | None], float] = {}

    def _detect_configured_media_types(self) -> set[str]:
        types: set[str] = set()
        for _, kind, _, _ in self.settings.parsed_arr_instances():
            if kind == "radarr":
                types.add("movie")
            elif kind == "sonarr":
                types.add("tv")
            elif kind == "lidarr" and self.settings.music_enabled:
                types.add("music")
        return types

    def start(self) -> None:
        if not self.settings.rss_enabled or self.settings.testing:
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._worker_loop(), name="virtual-rss-worker")
        instances = self.settings.parsed_arr_instances()
        mode = (
            f"arr({','.join(name for name, _, _, _ in instances)})"
            if instances
            else "pasivo (zero-config)"
        )
        logger.info(
            "RSS Virtual activado | modo=%s intervalo=%ds limite=%d/h,%d/dia espera_estreno=%.1fh",
            mode,
            self.settings.rss_search_interval,
            self.settings.rss_max_searches_per_hour,
            self.settings.rss_max_searches_per_day,
            self.settings.rss_min_missing_age_hours,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def budget_counts(self, now: int | None = None) -> tuple[int, int]:
        return await self.repository.rss_budget_counts(now)

    async def has_budget(self, now: int | None = None) -> bool:
        last_hour, last_day = await self.budget_counts(now)
        return (
            last_hour < self.settings.rss_max_searches_per_hour
            and last_day < self.settings.rss_max_searches_per_day
        )

    async def record_passive_search(
        self,
        *,
        media_type: str,
        category: str,
        query: str | None = None,
        imdb_id: str | None = None,
        tmdb_id: str | None = None,
        tvdb_id: str | None = None,
        season: int | None = None,
        episode: int | None = None,
        artist: str | None = None,
        album: str | None = None,
        release_ids: list[str] | None = None,
    ) -> bool:
        """Guarda una búsqueda de *arr en la watchlist pasiva si no hay sync *arr para ese medio."""
        if not self.settings.rss_enabled:
            return False
        if media_type in self._configured_media_types:
            return False
        title = (query or "").strip() or (
            " - ".join(p for p in (artist, album) if p) if media_type == "music" else ""
        )
        has_external_id = bool(imdb_id or tmdb_id or tvdb_id)
        if not any((title, has_external_id, artist, album)):
            return False
        now_mono = time.monotonic()
        scope = (media_type, season, episode)
        if has_external_id:
            self._recent_passive_id_searches[scope] = now_mono
        else:
            prev_ts = self._recent_passive_id_searches.get(scope)
            if prev_ts is not None and (now_mono - prev_ts) <= 15.0 and not release_ids:
                logger.debug("Watchlist pasiva: omitido fallback de texto inmediato tras búsqueda por ID (%s)", title)
                return False
        now = int(time.time())
        key = build_target_key(
            media_type,
            title=title,
            imdb_id=imdb_id,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            season=season,
            episode=episode,
            artist=artist,
            album=album,
        )
        # No rebuscar inmediatamente algo que *arr acaba de buscar en vivo: esperar al menos 1h.
        first_recheck = now + max(self.settings.rss_search_interval, 3600)
        expires_at = now + self.settings.rss_watchlist_ttl_days * 86400
        item = WatchlistItem(
            target_key=key,
            source="passive",
            media_type=media_type,
            category=category,
            title=title,
            imdb_id=imdb_id,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            season=season,
            episode=episode,
            artist=artist,
            album=album,
            released_at=0,
            created_at=now,
            last_seen_at=now,
            next_check_at=first_recheck,
            expires_at=expires_at,
        )
        await self.repository.upsert_passive_watchlist(item, now)
        for rid in release_ids or ():
            clean_rid = rid.strip().lower()
            if not clean_rid:
                continue
            self._recent_passive_releases[clean_rid] = key
            self._recent_passive_releases.move_to_end(clean_rid)
            while len(self._recent_passive_releases) > 1000:
                self._recent_passive_releases.popitem(last=False)
        logger.debug("Watchlist pasiva registrada: %s (próxima revisión en >=1h)", key)
        return True

    async def on_release_grabbed(self, release_id: str) -> None:
        """Limpia la entrada pasiva al iniciar descarga (tanto desde RSS como desde búsqueda interactiva)."""
        clean_rid = release_id.strip().lower()
        target_key = self._recent_passive_releases.pop(clean_rid, None)
        if target_key:
            await self.repository.remove_passive_target(target_key)
        await self.repository.remove_passive_by_release(clean_rid)

    async def sync_arr_wanted(self) -> tuple[int, int]:
        """Consulta las instancias Radarr/Sonarr/Lidarr configuradas y sincroniza rss_watchlist."""
        async with self._sync_lock:
            instances = self.settings.parsed_arr_instances()
            if not instances:
                return 0, 0
            now = int(time.time())
            grace_seconds = int(self.settings.rss_min_missing_age_hours * 3600)
            collected: dict[str, WatchlistItem] = {}
            synced_media_types: set[str] = set()
            failed_media_types: set[str] = set()
            kind_to_media = {"radarr": "movie", "sonarr": "tv", "lidarr": "music"}

            for name, kind, url, api_key in instances:
                media_type = kind_to_media.get(kind)
                if kind == "lidarr" and not self.settings.music_enabled:
                    continue
                try:
                    if kind == "radarr":
                        items = await self._fetch_radarr_missing(url, api_key, now, grace_seconds)
                    elif kind == "sonarr":
                        items = await self._fetch_sonarr_missing(url, api_key, now, grace_seconds)
                    elif kind == "lidarr":
                        items = await self._fetch_lidarr_missing(url, api_key, now, grace_seconds)
                    else:
                        continue
                    if media_type:
                        synced_media_types.add(media_type)
                    for item in items:
                        existing = collected.get(item.target_key)
                        if existing is None:
                            collected[item.target_key] = item
                        else:
                            # Conservar la fecha de estreno más reciente y los IDs más completos.
                            existing.released_at = max(existing.released_at, item.released_at)
                            existing.imdb_id = existing.imdb_id or item.imdb_id
                            existing.tmdb_id = existing.tmdb_id or item.tmdb_id
                            existing.tvdb_id = existing.tvdb_id or item.tvdb_id
                            existing.next_check_at = min(existing.next_check_at, item.next_check_at)
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    if media_type:
                        failed_media_types.add(media_type)
                    logger.warning("No se pudo sincronizar wanted de %s: %s", name, exc)

            if not synced_media_types:
                return 0, 0
            # Solo purgar objetivos antiguos de un media_type si TODAS sus instancias respondieron OK.
            purge_media_types = synced_media_types - failed_media_types
            deduped = list(collected.values())
            added, removed = await self.repository.sync_arr_watchlist(deduped, purge_media_types, now)
            self._last_sync_at = time.monotonic()
            if self._last_synced_count != len(deduped) or removed > 0:
                logger.info(
                    "RSS sync *arr | objetivos=%d (resueltos=%d)",
                    len(deduped),
                    removed,
                )
                self._last_synced_count = len(deduped)
            else:
                logger.debug("RSS sync *arr sin cambios | objetivos=%d", len(deduped))
            return len(deduped), removed

    async def _arr_get(self, url: str, api_key: str, path: str) -> object:
        response = await self.http.get(
            f"{url}{path}",
            headers={"X-Api-Key": api_key},
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()

    async def _fetch_active_queue_ids(self, url: str, api_key: str, api_ver: str, id_field: str) -> set[int]:
        """Devuelve IDs actualmente descargando o en cola sin avisos en *arr para no duplicar búsquedas."""
        try:
            data = await self._arr_get(url, api_key, f"/api/{api_ver}/queue?page=1&pageSize=250")
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return set()
        records = data.get("records", []) if isinstance(data, dict) else []
        active: set[int] = set()
        for rec in records:
            if not isinstance(rec, dict):
                continue
            status_low = str(rec.get("status") or "").lower()
            tracked_status = str(rec.get("trackedDownloadStatus") or "ok").lower()
            if status_low in {"downloading", "queued"} and tracked_status not in {"warning", "error"}:
                raw_id = rec.get(id_field)
                if raw_id is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        active.add(int(raw_id))
        return active

    async def _fetch_radarr_missing(
        self, url: str, api_key: str, now: int, grace_seconds: int
    ) -> list[WatchlistItem]:
        movies = await self._arr_get(url, api_key, "/api/v3/movie")
        if not isinstance(movies, list):
            return []
        active_movie_ids = await self._fetch_active_queue_ids(url, api_key, "v3", "movieId")
        items: list[WatchlistItem] = []
        for movie in movies:
            if not isinstance(movie, dict):
                continue
            if not movie.get("monitored") or movie.get("hasFile"):
                continue
            if movie.get("id") is not None and int(movie["id"]) in active_movie_ids:
                continue
            if not movie.get("isAvailable") or str(movie.get("status") or "").lower() in {"announced", "tba"}:
                continue
            title = str(movie.get("title") or "").strip()
            if not title:
                continue
            year = str(movie["year"]) if movie.get("year") else None
            tmdb_id = str(movie["tmdbId"]) if movie.get("tmdbId") else None
            imdb_id = str(movie["imdbId"]).strip() if movie.get("imdbId") else None
            dig_ts = _parse_iso_timestamp(movie.get("digitalRelease"))
            phys_ts = _parse_iso_timestamp(movie.get("physicalRelease"))
            cin_ts = _parse_iso_timestamp(movie.get("inCinemas"))
            added_ts = _parse_iso_timestamp(movie.get("added"))
            status_low = str(movie.get("status") or "").lower()
            past_home = [ts for ts in (dig_ts, phys_ts) if 0 < ts <= now]
            future_home = [ts for ts in (dig_ts, phys_ts) if ts > now]
            if past_home:
                released_at = min(past_home)
            elif future_home and status_low != "released":
                # Aún solo en cines con fecha digital/física futura conocida: esperar al estreno digital.
                continue
            elif status_low == "incinemas":
                # Solo en cines sin fecha digital: prioridad baja (detrás de estrenos digitales y TV emitida)
                # y cadencia lenta (backoff de backlog) en vez de rebuscar cada 4h.
                released_at = 0
            else:
                released_at = cin_ts or added_ts
            if released_at > now:
                continue
            if status_low == "incinemas" and not past_home:
                next_check = now + 18 * 3600
            else:
                next_check = released_at + grace_seconds if released_at > 0 and grace_seconds > 0 else now
            key = build_target_key("movie", title=title, year=year, imdb_id=imdb_id, tmdb_id=tmdb_id)
            items.append(
                WatchlistItem(
                    target_key=key,
                    source="arr",
                    media_type="movie",
                    category="2000",
                    title=title,
                    year=year,
                    imdb_id=imdb_id,
                    tmdb_id=tmdb_id,
                    released_at=released_at,
                    created_at=now,
                    last_seen_at=now,
                    next_check_at=next_check,
                )
            )
        if self.settings.rss_include_cutoff:
            cutoff_data = await self._arr_get(url, api_key, "/api/v3/wanted/cutoff?pageSize=250&monitored=true")
            records = cutoff_data.get("records", []) if isinstance(cutoff_data, dict) else []
            seen_keys = {item.target_key for item in items}
            for movie in records:
                if not isinstance(movie, dict) or not movie.get("monitored") or not movie.get("isAvailable"):
                    continue
                title = str(movie.get("title") or "").strip()
                if not title:
                    continue
                year = str(movie["year"]) if movie.get("year") else None
                tmdb_id = str(movie["tmdbId"]) if movie.get("tmdbId") else None
                imdb_id = str(movie["imdbId"]).strip() if movie.get("imdbId") else None
                key = build_target_key("movie", title=title, year=year, imdb_id=imdb_id, tmdb_id=tmdb_id)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                items.append(
                    WatchlistItem(
                        target_key=key,
                        source="arr",
                        media_type="movie",
                        category="2000",
                        title=title,
                        year=year,
                        imdb_id=imdb_id,
                        tmdb_id=tmdb_id,
                        released_at=0,
                        created_at=now,
                        last_seen_at=now,
                        next_check_at=now + 3600,
                    )
                )
        return items

    async def _fetch_sonarr_missing(
        self, url: str, api_key: str, now: int, grace_seconds: int
    ) -> list[WatchlistItem]:
        series_raw = await self._arr_get(url, api_key, "/api/v3/series")
        series_by_id: dict[int, dict] = {}
        if isinstance(series_raw, list):
            for entry in series_raw:
                if isinstance(entry, dict) and entry.get("id") is not None:
                    series_by_id[int(entry["id"])] = entry

        missing_records: list[dict] = []
        for page in range(1, 5):
            data = await self._arr_get(
                url,
                api_key,
                f"/api/v3/wanted/missing?page={page}&pageSize=250&sortKey=airDateUtc&sortDirection=descending&monitored=true",
            )
            if not isinstance(data, dict):
                break
            batch = data.get("records", [])
            if not isinstance(batch, list) or not batch:
                break
            missing_records.extend(r for r in batch if isinstance(r, dict))
            if len(missing_records) >= int(data.get("totalRecords", 0) or 0) or len(batch) < 250:
                break

        active_ep_ids = await self._fetch_active_queue_ids(url, api_key, "v3", "episodeId")

        # Agrupar episodios emitidos faltantes por (seriesId, seasonNumber)
        grouped: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for rec in missing_records:
            if not rec.get("monitored") or rec.get("hasFile"):
                continue
            if rec.get("id") is not None and int(rec["id"]) in active_ep_ids:
                continue
            sid = rec.get("seriesId")
            season = rec.get("seasonNumber")
            ep = rec.get("episodeNumber")
            if sid is None or season is None or ep is None:
                continue
            air_ts = _parse_iso_timestamp(rec.get("airDateUtc"))
            if air_ts <= 0 or air_ts > now:
                continue
            grouped.setdefault((int(sid), int(season)), []).append((int(ep), air_ts))

        items: list[WatchlistItem] = []
        for (sid, season), eps in grouped.items():
            series = series_by_id.get(sid, {})
            title = str(series.get("title") or "").strip()
            if not title:
                continue
            year = str(series["year"]) if series.get("year") else None
            tvdb_id = str(series["tvdbId"]) if series.get("tvdbId") else None
            imdb_id = str(series["imdbId"]).strip() if series.get("imdbId") else None
            tmdb_id = str(series["tmdbId"]) if series.get("tmdbId") else None

            # Comprobar si la temporada ya terminó de emitirse (pack de temporada) o sigue en emisión
            # (episodios sueltos, salvo temporadas muy largas con >=8 faltantes).
            season_stats: dict = {}
            for sea_entry in series.get("seasons") or []:
                if isinstance(sea_entry, dict) and sea_entry.get("seasonNumber") == season:
                    season_stats = sea_entry.get("statistics") or {}
                    break
            ep_aired = int(season_stats.get("episodeCount", 0) or 0)
            ep_total = int(season_stats.get("totalEpisodeCount", 0) or 0)
            has_next_airing = bool(season_stats.get("nextAiring"))
            prev_air_ts = _parse_iso_timestamp(season_stats.get("previousAiring"))
            recently_airing_continuing = (
                str(series.get("status") or "").lower() == "continuing"
                and prev_air_ts > 0
                and (now - prev_air_ts) < 14 * 86400
            )
            season_finished = (
                not has_next_airing
                and not recently_airing_continuing
                and ep_total > 0
                and ep_aired >= ep_total
            )
            use_season_pack = season > 0 and (
                (len(eps) >= _SEASON_GROUP_THRESHOLD and (season_finished or ep_total == 0))
                or len(eps) >= _ONGOING_SEASON_EPISODE_CAP
            )

            if use_season_pack:
                latest_air = max(air_ts for _, air_ts in eps)
                next_check = latest_air + grace_seconds if grace_seconds > 0 else now
                key = build_target_key(
                    "tv", title=title, tvdb_id=tvdb_id, tmdb_id=tmdb_id, imdb_id=imdb_id, season=season
                )
                items.append(
                    WatchlistItem(
                        target_key=key,
                        source="arr",
                        media_type="tv",
                        category="5000",
                        title=title,
                        year=year,
                        imdb_id=imdb_id,
                        tmdb_id=tmdb_id,
                        tvdb_id=tvdb_id,
                        season=season,
                        episode=None,
                        released_at=latest_air,
                        created_at=now,
                        last_seen_at=now,
                        next_check_at=next_check,
                    )
                )
            else:
                for ep_num, air_ts in sorted(eps):
                    next_check = air_ts + grace_seconds if grace_seconds > 0 else now
                    key = build_target_key(
                        "tv",
                        title=title,
                        tvdb_id=tvdb_id,
                        tmdb_id=tmdb_id,
                        imdb_id=imdb_id,
                        season=season,
                        episode=ep_num,
                    )
                    items.append(
                        WatchlistItem(
                            target_key=key,
                            source="arr",
                            media_type="tv",
                            category="5000",
                            title=title,
                            year=year,
                            imdb_id=imdb_id,
                            tmdb_id=tmdb_id,
                            tvdb_id=tvdb_id,
                            season=season,
                            episode=ep_num,
                            released_at=air_ts,
                            created_at=now,
                            last_seen_at=now,
                            next_check_at=next_check,
                        )
                    )
        if self.settings.rss_include_cutoff:
            cutoff_data = await self._arr_get(
                url,
                api_key,
                "/api/v3/wanted/cutoff?page=1&pageSize=250&sortKey=airDateUtc&sortDirection=descending&monitored=true",
            )
            cutoff_records = cutoff_data.get("records", []) if isinstance(cutoff_data, dict) else []
            seen_keys = {item.target_key for item in items}
            cutoff_grouped: dict[tuple[int, int], list[int]] = {}
            for rec in cutoff_records:
                if not isinstance(rec, dict) or not rec.get("monitored"):
                    continue
                sid = rec.get("seriesId")
                season = rec.get("seasonNumber")
                ep = rec.get("episodeNumber")
                if sid is None or season is None or ep is None:
                    continue
                cutoff_grouped.setdefault((int(sid), int(season)), []).append(int(ep))
            for (sid, season), ep_nums in cutoff_grouped.items():
                series = series_by_id.get(sid, {})
                title = str(series.get("title") or "").strip()
                if not title:
                    continue
                year = str(series["year"]) if series.get("year") else None
                tvdb_id = str(series["tvdbId"]) if series.get("tvdbId") else None
                imdb_id = str(series["imdbId"]).strip() if series.get("imdbId") else None
                tmdb_id = str(series["tmdbId"]) if series.get("tmdbId") else None
                if season > 0 and len(ep_nums) >= _SEASON_GROUP_THRESHOLD:
                    key = build_target_key(
                        "tv", title=title, tvdb_id=tvdb_id, tmdb_id=tmdb_id, imdb_id=imdb_id, season=season
                    )
                    if key not in seen_keys:
                        seen_keys.add(key)
                        items.append(
                            WatchlistItem(
                                target_key=key,
                                source="arr",
                                media_type="tv",
                                category="5000",
                                title=title,
                                year=year,
                                imdb_id=imdb_id,
                                tmdb_id=tmdb_id,
                                tvdb_id=tvdb_id,
                                season=season,
                                episode=None,
                                released_at=0,
                                created_at=now,
                                last_seen_at=now,
                                next_check_at=now + 3600,
                            )
                        )
                else:
                    for ep_num in sorted(set(ep_nums)):
                        key = build_target_key(
                            "tv",
                            title=title,
                            tvdb_id=tvdb_id,
                            tmdb_id=tmdb_id,
                            imdb_id=imdb_id,
                            season=season,
                            episode=ep_num,
                        )
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        items.append(
                            WatchlistItem(
                                target_key=key,
                                source="arr",
                                media_type="tv",
                                category="5000",
                                title=title,
                                year=year,
                                imdb_id=imdb_id,
                                tmdb_id=tmdb_id,
                                tvdb_id=tvdb_id,
                                season=season,
                                episode=ep_num,
                                released_at=0,
                                created_at=now,
                                last_seen_at=now,
                                next_check_at=now + 3600,
                            )
                        )
        return items

    async def _fetch_lidarr_missing(
        self, url: str, api_key: str, now: int, grace_seconds: int
    ) -> list[WatchlistItem]:
        data = await self._arr_get(url, api_key, "/api/v1/wanted/missing?page=1&pageSize=250&includeArtist=true")
        records = data.get("records", []) if isinstance(data, dict) else []
        active_album_ids = await self._fetch_active_queue_ids(url, api_key, "v1", "albumId")
        items: list[WatchlistItem] = []
        seen_keys: set[str] = set()
        for rec in records:
            if not isinstance(rec, dict) or not rec.get("monitored"):
                continue
            if rec.get("id") is not None and int(rec["id"]) in active_album_ids:
                continue
            album = str(rec.get("title") or "").strip()
            artist_obj = rec.get("artist")
            artist = str(artist_obj.get("artistName") or "").strip() if isinstance(artist_obj, dict) else ""
            if not album:
                continue
            released_at = _parse_iso_timestamp(rec.get("releaseDate"))
            if released_at > now:
                continue
            next_check = released_at + grace_seconds if released_at > 0 and grace_seconds > 0 else now
            key = build_target_key("music", artist=artist, album=album)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            items.append(
                WatchlistItem(
                    target_key=key,
                    source="arr",
                    media_type="music",
                    category="3000",
                    title=f"{artist} - {album}" if artist else album,
                    artist=artist or None,
                    album=album,
                    released_at=released_at,
                    created_at=now,
                    last_seen_at=now,
                    next_check_at=next_check,
                )
            )
        if self.settings.rss_include_cutoff:
            cutoff_data = await self._arr_get(
                url, api_key, "/api/v1/wanted/cutoff?page=1&pageSize=250&includeArtist=true"
            )
            cutoff_records = cutoff_data.get("records", []) if isinstance(cutoff_data, dict) else []
            for rec in cutoff_records:
                if not isinstance(rec, dict) or not rec.get("monitored"):
                    continue
                album = str(rec.get("title") or "").strip()
                artist_obj = rec.get("artist")
                artist = str(artist_obj.get("artistName") or "").strip() if isinstance(artist_obj, dict) else ""
                if not album:
                    continue
                key = build_target_key("music", artist=artist, album=album)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                items.append(
                    WatchlistItem(
                        target_key=key,
                        source="arr",
                        media_type="music",
                        category="3000",
                        title=f"{artist} - {album}" if artist else album,
                        artist=artist or None,
                        album=album,
                        released_at=0,
                        created_at=now,
                        last_seen_at=now,
                        next_check_at=now + 3600,
                    )
                )
        return items

    async def check_one_due_item(
        self, *, ignore_budget: bool = False, target_key: str | None = None
    ) -> tuple[WatchlistItem | None, int]:
        """Ejecuta 1 búsqueda controlada de fondo para el siguiente objetivo vencido (o uno concreto)."""
        async with self._check_lock:
            return await self._check_one_due_item_locked(ignore_budget=ignore_budget, target_key=target_key)

    async def _check_one_due_item_locked(
        self, *, ignore_budget: bool = False, target_key: str | None = None
    ) -> tuple[WatchlistItem | None, int]:
        if not ignore_budget and not await self.has_budget():
            logger.debug("RSS worker: presupuesto horario/diario alcanzado, esperando")
            return None, 0
        if self.airdcpp.is_busy_for_background(_INTERACTIVE_COOLDOWN_SECONDS):
            logger.debug("RSS worker: cediendo paso a búsqueda interactiva reciente")
            return None, 0
        if not await self.airdcpp.has_connected_hub():
            logger.debug("RSS worker: sin hub conectado en AirDC++, esperando")
            return None, 0

        now = int(time.time())
        if target_key:
            item = await self.repository.get_watchlist_item(target_key)
        else:
            item = await self.repository.next_due_watchlist_item(now)
        if item is None:
            return None, 0

        await self.repository.record_rss_search_event(now)
        try:
            if item.media_type == "music":
                results = await self.music_service.search(
                    None,
                    item.artist,
                    item.album or item.title,
                    max_variants=self.settings.rss_max_variants,
                    background=True,
                )
            else:
                has_tmdb_key = bool(self.settings.tmdb_api_key.get_secret_value().strip())
                usable_title = item.title.strip() if item.title and item.title != item.target_key else ""
                if usable_title and item.media_type == "movie" and item.year and not has_tmdb_key:
                    query_arg: str | None = f"{usable_title} ({item.year})"
                else:
                    query_arg = usable_title or None
                variant_offset = self.settings.rss_max_variants if item.check_count % 2 == 1 else 0
                results = await self.search_service.search(
                    query_arg,
                    item.category,
                    item.imdb_id,
                    item.tmdb_id,
                    item.tvdb_id,
                    item.season,
                    item.episode,
                    max_variants=self.settings.rss_max_variants,
                    variant_offset=variant_offset,
                    background=True,
                    season_inspect_max=self.settings.rss_season_inspect_max,
                )
        except AirDCError as exc:
            logger.warning("RSS worker: error buscando %r en AirDC++: %s", item.title, exc)
            # Reintentar en 30 min sin penalizar el backoff por fallo temporal de AirDC++.
            await self.repository.update_watchlist_check(
                item.target_key, now, now + 1800, item.check_count, item.last_found_count, False
            )
            return item, 0

        curated = self._curate_rss_results(results)
        new_hits = await self.repository.record_rss_results(item, curated, now)
        updated_item = item.model_copy(update={"check_count": item.check_count + 1})
        jitter = random.uniform(0.85, 1.15)
        next_check = compute_next_check(
            updated_item,
            now,
            had_new_hit=new_hits > 0,
            min_missing_age_hours=self.settings.rss_min_missing_age_hours,
            jitter=jitter,
        )
        await self.repository.update_watchlist_check(
            item.target_key,
            now,
            next_check,
            updated_item.check_count,
            len(curated),
            new_hits > 0,
        )
        if new_hits > 0:
            logger.info(
                "RSS hallazgo | %s -> %d nuevo(s) resultado(s) añadidos al feed (seleccionados=%d/%d)",
                self._item_label(item),
                new_hits,
                len(curated),
                len(results),
            )
        else:
            logger.debug(
                "RSS revisión sin novedades | %s (resultados=%d, intento=%d, próxima=%dh)",
                self._item_label(item),
                len(results),
                updated_item.check_count,
                max(1, (next_check - now) // 3600),
            )
        return item, new_hits

    @staticmethod
    def _curate_rss_results(results: list, limit: int = _MAX_RSS_RESULTS_PER_TARGET) -> list:
        """Deduplica copias idénticas de distintos peers y equilibra calidades (4K + 1080p + otras)."""
        if not results:
            return []
        deduped = []
        seen: set[tuple[str, int]] = set()
        for res in results:
            sig = (res.name.casefold().strip(), int(res.size // (100 * 1024 * 1024)))
            if sig in seen:
                continue
            seen.add(sig)
            deduped.append(res)
        if len(deduped) <= limit:
            return deduped
        uhd = [
            r
            for r in deduped
            if "2160p" in r.name.lower() or ("4k" in r.name.lower() and "1080p" not in r.name.lower())
        ]
        fhd = [r for r in deduped if r not in uhd and "1080p" in r.name.lower()]
        other = [r for r in deduped if r not in uhd and r not in fhd]
        selected: list = []
        for bucket, quota in ((uhd, 4), (fhd, 4), (other, 2)):
            for res in VirtualRssService._pick_balanced_by_language(bucket, quota):
                if len(selected) < limit and res not in selected:
                    selected.append(res)
        if len(selected) < limit:
            for res in deduped:
                if res not in selected:
                    selected.append(res)
                    if len(selected) >= limit:
                        break
        return selected

    @staticmethod
    def _quality_tier(name: str, size: int = 0) -> str:
        low = name.lower()
        if "remux" in low:
            return "remux"
        if "web-dl" in low or "webdl" in low or "webrip" in low:
            return "web"
        if "mhd" in low or "microhd" in low or (0 < size <= 10 * 1024**3 and "1080p" in low):
            return "compact"
        if "bluray" in low or "blu-ray" in low or "bdrip" in low or "uhdrip" in low:
            return "bluray"
        return "other"

    @staticmethod
    def _pick_balanced_by_language(bucket: list, quota: int) -> list:
        """Equilibra idiomas y tipos de fuente (Remux/BluRay/WEB-DL/mHD) dentro de cada resolución."""
        if len(bucket) <= quota:
            return bucket
        tier_rank = {"remux": 0, "bluray": 1, "web": 2, "compact": 3, "other": 4}
        ordered = sorted(
            bucket,
            key=lambda r: (tier_rank.get(VirtualRssService._quality_tier(r.name, int(r.size)), 4), -int(r.size)),
        )
        groups: dict[tuple[str, str], list] = {}
        for res in ordered:
            langs = getattr(res, "languages", None) or ()
            lang_key = str(langs[0]).lower() if langs else ""
            tier = VirtualRssService._quality_tier(res.name, int(res.size))
            groups.setdefault((lang_key, tier), []).append(res)
        if len(groups) <= 1:
            return ordered[:quota]
        # Alternar idiomas primero para que un solo idioma con varios tiers no desplace a otro idioma.
        by_lang: dict[str, list[list]] = {}
        for (lang_key, _), queue in groups.items():
            by_lang.setdefault(lang_key, []).append(queue)
        lang_queues: list[list] = []
        for tier_queues in by_lang.values():
            interleaved: list = []
            idx = 0
            while True:
                progressed = False
                for tq in tier_queues:
                    if idx < len(tq):
                        interleaved.append(tq[idx])
                        progressed = True
                if not progressed:
                    break
                idx += 1
            lang_queues.append(interleaved)
        picked: list = []
        idx = 0
        while len(picked) < quota:
            progressed = False
            for queue in lang_queues:
                if idx < len(queue):
                    picked.append(queue[idx])
                    progressed = True
                    if len(picked) >= quota:
                        break
            if not progressed:
                break
            idx += 1
        return picked

    @staticmethod
    def _item_label(item: WatchlistItem) -> str:
        label = item.title or item.target_key
        if item.media_type == "tv":
            suffix = (
                f" S{item.season:02d}E{item.episode:02d}"
                if item.season is not None and item.episode is not None
                else (f" S{item.season:02d}" if item.season is not None else "")
            )
            return f"Serie {label!r}{suffix}"
        if item.media_type == "music":
            return f"Música {label!r}"
        return f"Película {label!r}" + (f" ({item.year})" if item.year else "")

    async def _worker_loop(self) -> None:
        # Pequeña espera inicial tras el arranque para no interferir con peticiones de inicio.
        if await self._sleep(15.0):
            return
        while not self._stop_event.is_set():
            try:
                now_mono = time.monotonic()
                if now_mono - self._last_sync_at >= self.settings.rss_sync_interval:
                    await self.sync_arr_wanted()
                if now_mono - self._last_prune_at >= 86400.0:
                    await self.repository.prune_old_rss_items(self.settings.rss_retention_days)
                    await self.repository.prune_old_releases()
                    await self.repository.prune_folder_cache()
                    self._last_prune_at = now_mono
                item, _ = await self.check_one_due_item()
                if item is None:
                    delay = min(60.0, float(self.settings.rss_search_interval))
                else:
                    delay = float(self.settings.rss_search_interval) * random.uniform(0.85, 1.25)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error inesperado en el worker RSS Virtual")
                delay = 60.0
            if await self._sleep(delay):
                return

    async def _sleep(self, seconds: float) -> bool:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.1, seconds))
            return True
        except TimeoutError:
            return False

    async def status(self) -> dict[str, object]:
        stats = await self.repository.rss_stats()
        last_hour, last_day = await self.budget_counts()
        instances = [
            {"name": name, "type": kind}
            for name, kind, _, _ in self.settings.parsed_arr_instances()
        ]
        return {
            "enabled": self.settings.rss_enabled,
            "instances": instances,
            "watchlist": stats["watchlist"],
            "rss_items": stats["rss_items"],
            "folder_cache": stats["folder_cache"],
            "searches_last_hour": last_hour,
            "searches_last_day": last_day,
            "max_per_hour": self.settings.rss_max_searches_per_hour,
            "max_per_day": self.settings.rss_max_searches_per_day,
        }
