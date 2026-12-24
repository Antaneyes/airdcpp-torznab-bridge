from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from app.config import Settings
from app.models import SearchResult
from app.utils.text import (
    MULTI_SEASON_RE,
    SEASON_RE,
    detect_languages,
    episode_markers,
    is_multi_season_name,
    normalize_text,
    season_pattern,
)

if TYPE_CHECKING:
    from app.services.database import Repository

logger = logging.getLogger(__name__)
_VIDEO_EXTENSIONS = (".mkv", ".avi", ".mp4", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".webm")
_MIN_VIDEO_SIZE = 50 * 1024 * 1024
_SUSPICIOUS_EXPLICIT_SEASON_FILES = 25
_SUSPICIOUS_EXPLICIT_SEASON_BYTES = 80 * 1024**3
_MAX_QUEUE_WAIT_SECONDS = 30.0
_SEP_RE = re.compile(r"[ ._-]+")
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_LEADING_EP_NUM_RE = re.compile(r"^\s*0*(\d{1,3})\s*[-._ )]")
_AUDIO_ONLY_FOLDER_RE = re.compile(r"\b(?:ost|bso|soundtrack|flac|mp3|alac|wav|ape|lossless|320kbps)\b", re.I)
_MULTI_SEASON_STRIP_RE = re.compile(
    r"\s*(?:\[[^\]]*(?:temp\.?\s*\d|las\s+\d+\s*temp|serie\s+completa|temp\.?\s*completas)[^\]]*\]|"
    + MULTI_SEASON_RE.pattern
    + r")",
    re.I,
)
_NON_TV_PATH_SEGMENTS = frozenset(
    {
        "juegos",
        "juegos pc",
        "games",
        "pc games",
        "comics",
        "manga",
        "lectura",
        "ebooks",
        "libros",
        "audiolibros",
        "musica",
        "music",
        "roms",
        "meta quest",
        "vrsrc",
        "modelos 3d",
        "software",
        "programas",
        "peliculas",
        "movies",
        "documentales",
        "bso",
        "soundtrack",
        "soundtracks",
        "discografias",
        "discography",
        "eadir",
    }
)
_EXTRAS_NAME_RE = re.compile(
    r"\b(?:extras?|bonus|featurettes?|making[ ._-]+of|behind[ ._-]+the[ ._-]+scenes|deleted[ ._-]+scenes)\b",
    re.I,
)
_EXPLICIT_RESOLUTION_RE = re.compile(r"\b(m?2160p|m?1080p|1080i|m?720p|576p|480p)\b", re.I)
_FALLBACK_RESOLUTION_RE = re.compile(r"\b(4khdr|4k|uhd)\b|\[(2160|1080|720)\]", re.I)
_TECH_SUFFIX_EXTRACTORS = (
    ("resolution", _EXPLICIT_RESOLUTION_RE),
    (
        "source",
        re.compile(
            r"\b((?:AMZN|NF|DSNP|HMAX|ATVP)[ ._-]+)?"
            r"(WEB[ ._-]?DL|WEBRIP|BLU[ ._-]?RAY|BDREMUX|UHDREMUX|UHDRIP|BDRIP|BRRIP|REMUX|DVDRIP|HDTV)\b",
            re.I,
        ),
    ),
    (
        "audio",
        re.compile(
            r"\b(TRUEHD(?:[ ._-]*ATMOS)?|E[ -]?AC3|EAC3|DDP|DD\+|DD|AC3|DTS(?:[ ._-]?HD)?|AAC|OPUS|FLAC|ATMOS)"
            r"(?:[ ._-]*(\d[ .]\d))?\b",
            re.I,
        ),
    ),
    ("codec", re.compile(r"\b(HEVC|H[ .]?265|H[ .]?264|AVC|X265|X264|AV1)\b", re.I)),
)


class AirDCError(RuntimeError):
    pass


@dataclass
class _FilelistLockEntry:
    lock: asyncio.Lock
    users: int = 0


class AirDCClient:
    def __init__(self, http: httpx.AsyncClient, settings: Settings, repository: Repository | None = None):
        self.http = http
        self.settings = settings
        self.repository = repository
        token = base64.b64encode(
            f"{settings.airdcpp_user}:{settings.airdcpp_pass.get_secret_value()}".encode()
        ).decode()
        self._headers = {"Authorization": f"Basic {token}"}
        self.search_semaphore = asyncio.Semaphore(settings.airdcpp_max_active_searches)
        self._filelist_locks_guard = asyncio.Lock()
        self._filelist_locks: dict[str, _FilelistLockEntry] = {}
        self._active_interactive = 0
        self._last_interactive_at = 0.0

    def is_busy_for_background(self, cooldown: float = 45.0) -> bool:
        """True si hay una búsqueda interactiva activa o reciente, o el semáforo está ocupado."""
        if self._active_interactive > 0 or self.search_semaphore.locked():
            return True
        return self._last_interactive_at > 0 and (time.monotonic() - self._last_interactive_at) < cooldown

    async def has_connected_hub(self) -> bool:
        try:
            response = await self.http.get(f"{self.settings.airdcpp_url}/api/v1/hubs", headers=self.headers)
            if response.status_code != 200:
                return False
            hubs = response.json()
            if not isinstance(hubs, list) or not hubs:
                return False
            for hub in hubs:
                if not isinstance(hub, dict):
                    continue
                state = hub.get("connect_state")
                if not isinstance(state, dict) or state.get("id") == "connected":
                    return True
            return False
        except (httpx.HTTPError, ValueError):
            return False

    @asynccontextmanager
    async def _filelist_lock(self, cid: str) -> AsyncIterator[None]:
        """Serializa todos los movimientos de una misma lista remota."""
        async with self._filelist_locks_guard:
            entry = self._filelist_locks.setdefault(cid, _FilelistLockEntry(asyncio.Lock()))
            entry.users += 1
        acquired = False
        try:
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            async with self._filelist_locks_guard:
                entry.users -= 1
                if entry.users == 0 and self._filelist_locks.get(cid) is entry:
                    del self._filelist_locks[cid]

    @property
    def headers(self) -> dict[str, str]:
        return self._headers

    async def ready(self) -> bool:
        try:
            response = await self.http.get(f"{self.settings.airdcpp_url}/api/v1/hubs", headers=self.headers)
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def bundles(self) -> list[dict]:
        try:
            response = await self.http.get(
                f"{self.settings.airdcpp_url}/api/v1/queue/bundles/0/1000", headers=self.headers
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AirDCError(f"No se pudo consultar la cola de AirDC++: {exc}") from exc

    async def search(
        self,
        variants: list[str],
        season: int | None = None,
        extensions: tuple[str, ...] = (),
        folder_filter: Callable[[dict], bool] | None = None,
        *,
        background: bool = False,
        season_inspect_max: int | None = None,
    ) -> list[SearchResult]:
        collected: dict[str, SearchResult] = {}
        if not background:
            self._active_interactive += 1
            self._last_interactive_at = time.monotonic()
        try:
            async with self.search_semaphore:
                for variant in variants:
                    for result in await self._search_once(
                        variant,
                        season,
                        extensions,
                        folder_filter,
                        season_inspect_max=season_inspect_max,
                    ):
                        existing = collected.get(result.release_id)
                        if not existing or len(result.name) > len(existing.name):
                            collected[result.release_id] = result
                    if collected:
                        break
        finally:
            if not background:
                self._active_interactive = max(0, self._active_interactive - 1)
                self._last_interactive_at = time.monotonic()
        return list(collected.values())

    @asynccontextmanager
    async def _search_session(self) -> AsyncIterator[str | int]:
        instance_id: str | int | None = None
        try:
            response = await self.http.post(f"{self.settings.airdcpp_url}/api/v1/search", json={}, headers=self.headers)
            response.raise_for_status()
            created_id: str | int = response.json()["id"]
            instance_id = created_id
            yield created_id
        finally:
            if instance_id is not None and not self.http.is_closed:
                try:
                    await self.http.delete(
                        f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}", headers=self.headers
                    )
                except (httpx.HTTPError, RuntimeError):
                    logger.warning("No se pudo eliminar la búsqueda AirDC++ %s", instance_id)

    async def _search_once(
        self,
        query: str,
        season: int | None,
        extensions: tuple[str, ...],
        folder_filter: Callable[[dict], bool] | None = None,
        *,
        season_inspect_max: int | None = None,
    ) -> list[SearchResult]:
        inspect_limit = self.settings.season_inspect_max if season_inspect_max is None else season_inspect_max
        try:
            async with self._search_session() as instance_id:
                query_data: dict[str, object] = {"pattern": query}
                if season is None and extensions:
                    # En películas y episodios sueltos filtrar por tipo vídeo y tamaño mínimo
                    # evita consumir el límite por usuario del protocolo ADC con nfo/jpg/srt/epub.
                    query_data.update(file_type="video", min_size=_MIN_VIDEO_SIZE)

                inspected_folders: set[tuple[str, str]] = set()
                if season is not None:
                    # En una busqueda amplia, los episodios individuales pueden
                    # agotar el limite de resultados del protocolo ADC y ocultar la
                    # carpeta que contiene la temporada. AirDC permite pedir solo
                    # directorios, que son los candidatos mas utiles para Sonarr.
                    directory_query = {**query_data, "file_type": "directory"}
                    dir_raw = await self._collect_search_results(instance_id, directory_query)
                    raw = await self._inspect_ambiguous_season_folders(
                        dir_raw, query, season, inspected_folders, folder_filter, season_inspect_max=inspect_limit
                    )
                    converted = self._convert_results(raw, query, season, extensions)
                    if converted:
                        logger.debug(
                            "Temporada S%02d resuelta priorizando carpetas: resultados=%d",
                            season,
                            len(converted),
                        )
                        return converted
                    if dir_raw and len(inspected_folders) < inspect_limit:
                        # El hub soportó file_type="directory" y ya inspeccionamos todas
                        # las carpetas candidatas; evitar un segundo hub_search evita
                        # chocar con el anti-flood del hub durante todo search_timeout.
                        return []

                raw = await self._collect_search_results(instance_id, query_data)
                if season is not None:
                    raw = await self._inspect_ambiguous_season_folders(
                        raw, query, season, inspected_folders, folder_filter, season_inspect_max=inspect_limit
                    )
                return self._convert_results(raw, query, season, extensions)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AirDCError(f"Falló la búsqueda '{query}': {exc}") from exc

    async def search_directories(self, pattern: str, *, background: bool = False) -> list[dict]:
        """Busca solo carpetas y devuelve los resultados crudos de AirDC++.

        Se usa para música: un álbum es una carpeta y su ruta (con el artista en
        una carpeta superior) se necesita para validar y nombrar el resultado.
        """
        if not background:
            self._active_interactive += 1
            self._last_interactive_at = time.monotonic()
        try:
            async with self.search_semaphore:
                try:
                    async with self._search_session() as instance_id:
                        return await self._collect_search_results(
                            instance_id, {"pattern": pattern, "file_type": "directory"}
                        )
                except (httpx.HTTPError, KeyError, ValueError) as exc:
                    raise AirDCError(f"Falló la búsqueda '{pattern}': {exc}") from exc
        finally:
            if not background:
                self._active_interactive = max(0, self._active_interactive - 1)
                self._last_interactive_at = time.monotonic()

    async def open_filelist_ids(self) -> set[str] | None:
        try:
            response = await self.http.get(f"{self.settings.airdcpp_url}/api/v1/filelists", headers=self.headers)
            response.raise_for_status()
            return {str(value.get("id")) for value in response.json() if value.get("id") is not None}
        except (httpx.HTTPError, ValueError):
            return None

    @asynccontextmanager
    async def _filelist_session(
        self, cid: str, hub_url: str, root_path: str, open_cids: set[str] | None = None
    ) -> AsyncIterator[tuple[bool, list[bool], str]]:
        """Abre o reutiliza una lista remota en ``root_path`` y la restaura/cierra al salir."""
        async with self._filelist_lock(cid):
            opened = False
            original_path = ""
            restore_needed = [False]
            try:
                if open_cids is None:
                    existing = await self.http.get(
                        f"{self.settings.airdcpp_url}/api/v1/filelists", headers=self.headers
                    )
                    existing.raise_for_status()
                    is_open = any(str(value.get("id")) == cid for value in existing.json())
                else:
                    is_open = cid in open_cids
                if is_open:
                    if not await self._wait_filelist(cid):
                        yield False, restore_needed, original_path
                        return
                    original_path = await self._filelist_path(cid)
                    if original_path != root_path:
                        await self._change_filelist_directory(cid, root_path)
                        restore_needed[0] = True
                    logger.debug(
                        "Reutilizando lista abierta cid=%s ruta_inicial=%r ruta_inspeccion=%r",
                        cid,
                        original_path,
                        root_path,
                    )
                else:
                    response = await self.http.post(
                        f"{self.settings.airdcpp_url}/api/v1/filelists",
                        json={"user": {"cid": cid, "hub_url": hub_url}, "directory": root_path},
                        headers=self.headers,
                    )
                    if response.status_code == 409:
                        yield False, restore_needed, original_path
                        return
                    response.raise_for_status()
                    opened = True
                    if not await self._wait_filelist(cid, root_path):
                        yield False, restore_needed, original_path
                        return
                yield True, restore_needed, original_path
            finally:
                if opened and not self.http.is_closed:
                    try:
                        await self.http.delete(
                            f"{self.settings.airdcpp_url}/api/v1/filelists/{cid}", headers=self.headers
                        )
                    except (httpx.HTTPError, RuntimeError):
                        logger.warning("No se pudo cerrar la lista parcial %s", cid)
                elif restore_needed[0] and original_path and not self.http.is_closed:
                    try:
                        await self._change_filelist_directory(cid, original_path)
                        logger.debug("Lista cid=%s restaurada en %r", cid, original_path)
                    except (AirDCError, httpx.HTTPError, RuntimeError):
                        logger.warning("No se pudo restaurar la lista cid=%s en %r", cid, original_path)

    async def folder_items(self, folder: dict, open_cids: set[str] | None = None) -> list[dict] | None:
        """Lista el contenido de una carpeta remota con una lista parcial."""
        users = folder.get("users")
        user = users.get("user", {}) if isinstance(users, dict) else {}
        cid = str(user.get("cid") or "")
        hub_url = str(user.get("hub_url") or "")
        root_path = str(folder.get("path") or "")
        if not cid or not hub_url or not root_path:
            return None
        try:
            async with self._filelist_session(cid, hub_url, root_path, open_cids) as (ready, _, _):
                if not ready:
                    return None
                return await self._filelist_items(cid, root_path)
        except (AirDCError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            logger.debug("No se pudo inspeccionar la carpeta %r: %s", folder.get("name"), exc)
            return None

    @staticmethod
    def _hub_search_queue_wait(response: httpx.Response, cap: float = _MAX_QUEUE_WAIT_SECONDS) -> float:
        if not response.content:
            return 0.0
        try:
            payload = response.json()
        except ValueError:
            return 0.0
        if not isinstance(payload, dict):
            return 0.0
        queue_time_ms = float(payload.get("queue_time", 0) or 0)
        if queue_time_ms <= 0:
            return 0.0
        return min(queue_time_ms / 1000.0, cap)

    async def _collect_search_results(self, instance_id: str | int, query_data: dict[str, object]) -> list[dict]:
        response = await self.http.post(
            f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}/hub_search",
            json={"query": query_data, "hub_urls": []},
            headers=self.headers,
        )
        response.raise_for_status()
        queue_wait = self._hub_search_queue_wait(response)
        if queue_wait > 0:
            logger.debug(
                "Búsqueda en cola por intervalo del hub: esperando %.2fs pattern=%r",
                queue_wait,
                query_data.get("pattern"),
            )
            await asyncio.sleep(queue_wait)
        deadline = time.monotonic() + self.settings.search_timeout
        raw: list[dict] = []
        previous = -1
        stable = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(self.settings.search_poll_interval)
            response = await self.http.get(
                f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}/results/0/{self.settings.search_max_results}",
                headers=self.headers,
            )
            response.raise_for_status()
            raw = response.json()
            if raw and len(raw) == previous:
                stable += 1
                if stable >= self.settings.search_stable_cycles:
                    break
            else:
                stable = 0
            previous = len(raw)
        return raw

    def _convert_results(
        self, raw: list[dict], query: str, season: int | None, extensions: tuple[str, ...]
    ) -> list[SearchResult]:
        output: list[SearchResult] = []
        seen_locations: dict[tuple[str, str, bool], int] = {}
        season_re = season_pattern(season) if season is not None else None
        verified_folders = self._verified_season_folders(raw, season) if season is not None else {}
        explicit_seasons = 0
        for item in raw:
            if item.get("_suppressed"):
                continue
            name = str(item.get("name", ""))
            raw_type = item.get("type", "file")
            item_type = str(raw_type.get("id", "file") if isinstance(raw_type, dict) else raw_type)
            size = int(float(item.get("size", 0)))
            if not name or size <= 0:
                continue
            display_name = str(item.get("_verified_display") or name)
            normalized_name = normalize_text(name)
            if season_re:
                if item_type not in {"directory", "bundle"}:
                    continue
                if not item.get("_verified_display"):
                    if _AUDIO_ONLY_FOLDER_RE.search(name):
                        continue
                    if is_multi_season_name(name):
                        continue
                    matches_season = bool(season_re.search(normalized_name))
                    if not matches_season:
                        display_name = verified_folders.get(str(item.get("id")), "")
                        if not display_name:
                            continue
                    else:
                        explicit_seasons += 1
            if not season_re and extensions and item_type == "file" and not name.lower().endswith(extensions):
                continue
            tth = item.get("tth")
            users = item.get("users")
            if isinstance(users, dict):
                user_count = int(users.get("count", 1 if "user" in users else 0) or 0)
            elif isinstance(users, list):
                user_count = len(users)
            else:
                user_count = int(users or 0)
            availability = max(1, int(item.get("hits", 0) or 0), user_count)
            user = item.get("users", {}).get("user", {}) if isinstance(item.get("users"), dict) else {}
            source_cid = str(user.get("cid") or "") or None
            source_hub_url = str(user.get("hub_url") or "") or None
            source_path = str(item.get("path") or "") or None
            identity = str(
                tth
                or f"{normalized_name}:{size}:{item_type}:{source_cid or ''}:{normalize_text(source_path or '')}"
            )
            release_id = hashlib.sha1(identity.encode()).hexdigest()
            result = SearchResult(
                release_id=release_id,
                name=display_name,
                size=size,
                tth=tth,
                item_type=item_type,
                source_id=item.get("id"),
                query=query,
                published_at=max(0, int(float(item.get("time", 0) or 0))),
                availability=availability,
                source_name=name,
                source_path=source_path,
                source_cid=source_cid,
                source_hub_url=source_hub_url,
                download_via_filelist=bool(item.get("_download_via_filelist")),
                selected_files=list(item.get("_selected_files") or []),
            )
            if source_cid and source_path:
                loc_key = (source_cid, source_path.casefold(), bool(result.selected_files))
                existing_index = seen_locations.get(loc_key)
                if existing_index is not None:
                    existing = output[existing_index]
                    new_rank = (result.download_via_filelist, len(result.name))
                    old_rank = (existing.download_via_filelist, len(existing.name))
                    if new_rank > old_rank:
                        output[existing_index] = result
                    continue
                seen_locations[loc_key] = len(output)
            output.append(result)
        if season is not None:
            logger.debug(
                "Temporada S%02d: explicitas=%d verificadas_por_resultados=%d verificadas_por_lista=%d salida=%d",
                season,
                explicit_seasons,
                len(verified_folders),
                sum(bool(item.get("_download_via_filelist")) for item in raw),
                len(output),
            )
        return output

    @staticmethod
    def _verified_season_folders(raw: list[dict], season: int) -> dict[str, str]:
        """Valida carpetas genericas usando los videos descendientes de la misma respuesta."""
        videos_by_cid: dict[str, list[tuple[dict, str, list[tuple[int, int]]]]] = {}
        for child in raw:
            raw_type = child.get("type", "file")
            item_type = str(raw_type.get("id", "file") if isinstance(raw_type, dict) else raw_type)
            name = str(child.get("name") or "")
            if item_type != "file" or not name.lower().endswith(_VIDEO_EXTENSIONS):
                continue
            markers = episode_markers(name)
            if not markers:
                continue
            user = child.get("users", {}).get("user", {}) if isinstance(child.get("users"), dict) else {}
            cid = str(user.get("cid") or "")
            if cid:
                videos_by_cid.setdefault(cid, []).append((child, str(child.get("path") or "").casefold(), markers))

        season_re = season_pattern(season)
        verified: dict[str, str] = {}
        for folder in raw:
            raw_type = folder.get("type", "directory")
            item_type = str(raw_type.get("id", "directory") if isinstance(raw_type, dict) else raw_type)
            if item_type not in {"directory", "bundle"}:
                continue
            folder_name = str(folder.get("name") or "")
            if not folder_name or (
                season_re.search(normalize_text(folder_name)) and not is_multi_season_name(folder_name)
            ):
                continue
            user = folder.get("users", {}).get("user", {}) if isinstance(folder.get("users"), dict) else {}
            cid = str(user.get("cid") or "")
            prefix = str(folder.get("path") or "").casefold()
            if not cid or not prefix:
                continue
            descendants = [
                (child, markers)
                for child, path, markers in videos_by_cid.get(cid, ())
                if path.startswith(prefix)
            ]
            if not descendants or any(any(m[0] != season for m in markers) for _, markers in descendants):
                continue
            episodes = sorted({m[1] for _, markers in descendants for m in markers if m[1] != 0})
            if len(episodes) < 2 or episodes != list(range(1, episodes[-1] + 1)):
                continue
            declared_files = int(raw_type.get("files", 0) or 0) if isinstance(raw_type, dict) else 0
            child_size = sum(int(float(child.get("size", 0) or 0)) for child, _ in descendants)
            folder_size = int(float(folder.get("size", 0) or 0))
            coverage = child_size / folder_size if folder_size else 0
            if declared_files != len(descendants) and coverage < 0.98:
                continue
            suffix = AirDCClient._common_technical_suffix(
                [str(child.get("name") or "") for child, _ in descendants], folder_name
            )
            display = f"{folder_name} S{season:02d}"
            if suffix:
                display += f" {suffix}"
            verified[str(folder.get("id"))] = display
        return verified

    @staticmethod
    def _format_tech_token(kind: str, raw_value: str) -> tuple[str, str]:
        """Devuelve (clave_equivalencia, etiqueta_sonarr) para un atributo técnico."""
        cleaned = _SEP_RE.sub(" ", raw_value).strip()
        norm = normalize_text(cleaned)
        if kind == "resolution":
            low = norm.removeprefix("m")
            if low in {"4k", "4khdr", "uhd", "2160", "2160p"}:
                return "2160p", "2160p"
            if low in {"1080", "720", "576", "480"}:
                return f"{low}p", f"{low}p"
            return low, low
        if kind == "source":
            parts = cleaned.split()
            prefix = ""
            if len(parts) >= 2 and parts[0].upper() in {"AMZN", "NF", "DSNP", "HMAX", "ATVP"}:
                prefix = f"{parts[0].upper()} "
                core = "".join(parts[1:]).lower()
            else:
                core = "".join(parts).lower()
            canonical = {
                "webdl": "WEB-DL",
                "webrip": "WEBRip",
                "bluray": "BluRay",
                "bdremux": "BDRemux",
                "uhdremux": "UHDRemux",
                "uhdrip": "UHDRip",
                "bdrip": "BDRip",
                "brrip": "BRRip",
                "remux": "Remux",
                "dvdrip": "DVDRip",
                "hdtv": "HDTV",
            }.get(core, cleaned)
            return core, f"{prefix}{canonical}"
        if kind == "codec":
            compact = norm.replace(" ", "")
            if compact in {"hevc", "h265", "x265"}:
                label = "H.265" if compact == "h265" else ("x265" if compact == "x265" else "HEVC")
                return "hevc", label
            if compact in {"avc", "h264", "x264"}:
                label = "H.264" if compact == "h264" else ("x264" if compact == "x264" else "AVC")
                return "avc", label
            return compact, cleaned.upper() if compact == "av1" else cleaned
        if kind == "audio":
            ch_match = re.search(r"(\d)[ .](\d)$", raw_value.strip())
            channels = f" {ch_match.group(1)}.{ch_match.group(2)}" if ch_match else ""
            base = raw_value.strip()[: ch_match.start()].strip() if ch_match else raw_value.strip()
            base_norm = normalize_text(base).replace(" ", "")
            if base.upper() == "DD+" or base_norm in {"ddp", "eac3"}:
                key = "eac3"
                label = "DDP" if base_norm == "ddp" or base.upper() == "DD+" else "EAC3"
            elif base_norm in {"ac3", "dd"}:
                key = "ac3"
                label = "AC3" if base_norm == "ac3" else "DD"
            elif base_norm == "dtshd":
                key, label = "dtshd", "DTS-HD"
            elif base_norm == "truehdatmos":
                key, label = "truehdatmos", "TrueHD Atmos"
            else:
                key = base_norm
                label = _SEP_RE.sub(" ", base).strip()
            return key, f"{label}{channels}"
        return norm, cleaned

    @staticmethod
    def _common_technical_suffix(names: list[str], fallback_name: str = "", extra_fallback: str = "") -> str:
        common: list[str] = []
        fallbacks = [fb for fb in (fallback_name, extra_fallback) if fb]
        for kind, pattern in _TECH_SUFFIX_EXTRACTORS:
            counts: dict[str, tuple[int, str]] = {}
            for name in names:
                match = pattern.search(name)
                if not match and kind == "resolution":
                    match = _FALLBACK_RESOLUTION_RE.search(name)
                if not match:
                    continue
                key, label = AirDCClient._format_tech_token(kind, match.group(0))
                prev_count, prev_label = counts.get(key, (0, label))
                counts[key] = (prev_count + 1, prev_label if len(prev_label) >= len(label) else label)
            chosen = ""
            if counts and names:
                best_count, best_label = max(counts.values(), key=lambda entry: entry[0])
                # Aceptamos mayoría clara (>= 80 %) para tolerar un episodio suelto sin etiqueta.
                if best_count * 5 >= len(names) * 4:
                    chosen = best_label
            if not chosen:
                for fb in fallbacks:
                    # En resolución, una etiqueta explícita (1080p/720p) siempre prevalece sobre
                    # "Master 4K" o "UHD" para no marcar un 1080p como 2160p.
                    fb_match = pattern.search(fb)
                    if not fb_match and kind == "resolution":
                        fb_match = _FALLBACK_RESOLUTION_RE.search(fb)
                    if fb_match:
                        _, chosen = AirDCClient._format_tech_token(kind, fb_match.group(0))
                        break
            if chosen:
                common.append(chosen)
        languages = [set(detect_languages(name)) for name in names]
        shared = set.intersection(*languages) if languages else set()
        if not shared:
            for fb in fallbacks:
                fb_langs = set(detect_languages(fb))
                if fb_langs:
                    shared = fb_langs
                    break
        if "Spanish" in shared:
            common.append("SPANISH")
        if "English" in shared:
            common.append("ENGLISH")
        return " ".join(common)

    @staticmethod
    def _is_non_tv_path(path: str) -> bool:
        segments = [normalize_text(seg) for seg in path.replace("\\", "/").split("/") if seg]
        return any(seg in _NON_TV_PATH_SEGMENTS for seg in segments[:-1])

    @staticmethod
    def _is_suspicious_explicit_season(item: dict) -> bool:
        """Detecta carpetas nombradas como temporada única que podrían ocultar otras temporadas
        o cuyo tamaño no fue anunciado por el peer remoto (size == 0 en DC++/NMDC)."""
        raw_type = item.get("type", {})
        if not isinstance(raw_type, dict):
            return False
        files = int(raw_type.get("files", 0) or 0)
        dirs = int(raw_type.get("directories", 0) or 0)
        size = int(float(item.get("size", 0) or 0))
        return (
            size == 0
            or dirs >= 1
            or files >= _SUSPICIOUS_EXPLICIT_SEASON_FILES
            or size >= _SUSPICIOUS_EXPLICIT_SEASON_BYTES
        )

    @staticmethod
    def _clean_synthetic_season_base(folder_name: str, fallback_query: str) -> str:
        """Limpia rangos multitemporada ('[Las 5 Temp.]', 'S01-S09') antes de añadir Sxx."""
        cleaned = _MULTI_SEASON_STRIP_RE.sub("", folder_name).strip(" -._")
        cleaned = " ".join(cleaned.split())
        return cleaned or folder_name or fallback_query

    async def _inspect_ambiguous_season_folders(
        self,
        raw: list[dict],
        query: str,
        season: int,
        inspected_folders: set[tuple[str, str]] | None = None,
        folder_filter: Callable[[dict], bool] | None = None,
        *,
        season_inspect_max: int | None = None,
    ) -> list[dict]:
        """Inspecciona listas parciales para carpetas genéricas, multitemporada y sospechosas."""
        inspect_limit = self.settings.season_inspect_max if season_inspect_max is None else season_inspect_max
        already_verified = self._verified_season_folders(raw, season)
        seen_folders = inspected_folders if inspected_folders is not None else set()
        eligible: list[tuple[dict, bool]] = []
        dirs_raw = 0
        rejected = {
            "verified": 0,
            "audio": 0,
            "extras": 0,
            "size": 0,
            "files": 0,
            "non_tv_path": 0,
            "filter": 0,
            "explicit_ok": 0,
            "other_season": 0,
        }
        for item in raw:
            raw_type = item.get("type", {})
            if not isinstance(raw_type, dict) or raw_type.get("id") != "directory":
                continue
            dirs_raw += 1
            name = str(item.get("name") or "")
            if str(item.get("id")) in already_verified:
                rejected["verified"] += 1
                continue
            if _AUDIO_ONLY_FOLDER_RE.search(name):
                rejected["audio"] += 1
                continue
            if season != 0 and _EXTRAS_NAME_RE.search(name):
                rejected["extras"] += 1
                continue
            size = int(float(item.get("size", 0) or 0))
            files = int(raw_type.get("files", 0) or 0)
            directories = int(raw_type.get("directories", 0) or 0)
            # En DC++/NMDC sin extensión ASCH/DU, las carpetas padre pueden llegar con size=0
            # y/o files=0 (p. ej. solo subcarpetas de temporada en la raíz). Solo descartamos
            # cuando el tamaño es conocido y pequeño, o cuando sabemos que no hay subcarpetas
            # y el peer sí reportó tamaño o conteo (<2 archivos).
            if 0 < size < 100 * 1024 * 1024:
                rejected["size"] += 1
                continue
            if files < 2 and directories == 0 and (size > 0 or files > 0):
                rejected["files"] += 1
                continue
            folder_path = str(item.get("path") or "")
            if self._is_non_tv_path(folder_path):
                rejected["non_tv_path"] += 1
                continue
            if folder_filter is not None and not folder_filter(item):
                rejected["filter"] += 1
                continue

            multi_season = is_multi_season_name(name)
            matches_requested = bool(season_pattern(season).search(name)) and not multi_season
            if matches_requested:
                # Las carpetas que dicen ser la temporada pedida pero tienen subcarpetas,
                # muchos archivos, un tamaño enorme o size=0 se verifican para sanearlas/medirlas.
                if not self._is_suspicious_explicit_season(item):
                    rejected["explicit_ok"] += 1
                    continue
                eligible.append((item, True))
                continue
            # Si declara explícitamente OTRA temporada única (p. ej. S03 buscando S01), la saltamos.
            if not multi_season and SEASON_RE.search(name):
                rejected["other_season"] += 1
                continue
            eligible.append((item, False))

        # Priorizar siempre carpetas con tamaño confirmado (size > 0) antes que size == 0
        # para no gastar season_inspect_max en carpetas sin metadatos cuando hay candidatas confirmadas.
        eligible.sort(
            key=lambda pair: (
                -int(pair[1] and int(float(pair[0].get("size", 0) or 0)) > 0),
                -int(int(float(pair[0].get("size", 0) or 0)) > 0),
                -int(pair[1]),
                -int(int((pair[0].get("type") or {}).get("directories", 0) or 0) > 0),
                -int(float(pair[0].get("size", 0) or 0)),
            )
        )

        candidates: list[tuple[dict, bool]] = []
        candidate_cids: set[str] = set()
        for item, is_explicit in eligible:
            if inspect_limit <= 0:
                break
            users = item.get("users")
            user = users.get("user", {}) if isinstance(users, dict) else {}
            cid = str(user.get("cid") or "")
            folder_path = str(item.get("path") or "")
            if not cid or cid in candidate_cids or (cid, folder_path) in seen_folders:
                continue
            seen_folders.add((cid, folder_path))
            candidate_cids.add(cid)
            candidates.append((item, is_explicit))
            if len(candidates) >= inspect_limit:
                break

        # Comprobar caché persistente de carpetas ya inspeccionadas (evita reabrir listas
        # parciales a los mismos peers si la carpeta mantiene exactamente el mismo tamaño y ficheros).
        cached_outcomes: list[tuple[dict, bool, str, dict | None]] = []
        to_inspect: list[tuple[dict, bool, str, str, int, int, int]] = []
        for item, is_explicit in candidates:
            users = item.get("users")
            user = users.get("user", {}) if isinstance(users, dict) else {}
            cid = str(user.get("cid") or "")
            folder_path = str(item.get("path") or "")
            raw_type = item.get("type", {})
            f_size = int(float(item.get("size", 0) or 0))
            f_files = int(raw_type.get("files", 0) or 0) if isinstance(raw_type, dict) else 0
            f_dirs = int(raw_type.get("directories", 0) or 0) if isinstance(raw_type, dict) else 0
            if self.repository is not None:
                hit, cached_status, cached_res = await self.repository.get_cached_folder_inspection(
                    cid, folder_path, season, f_size, f_files, f_dirs
                )
                if hit:
                    if cached_res is not None:
                        cached_res = {**cached_res, "users": item.get("users"), "hits": item.get("hits", 1)}
                    cached_outcomes.append((item, is_explicit, cached_status, cached_res))
                    continue
            to_inspect.append((item, is_explicit, cid, folder_path, f_size, f_files, f_dirs))

        semaphore = asyncio.Semaphore(self.settings.season_inspect_concurrency)
        open_cids = await self.open_filelist_ids() if to_inspect else None

        async def inspect(
            item: dict, is_explicit: bool, cid: str, folder_path: str, f_size: int, f_files: int, f_dirs: int
        ) -> tuple[dict, bool, str, dict | None]:
            async with semaphore:
                status, result = await self._inspect_partial_filelist_detailed(item, query, season, open_cids)
            if self.repository is not None and status in {"verified", "invalid"}:
                await self.repository.save_cached_folder_inspection(
                    cid, folder_path, season, f_size, f_files, f_dirs, status, result
                )
            return item, is_explicit, status, result

        live_outcomes = await asyncio.gather(*(inspect(*entry) for entry in to_inspect)) if to_inspect else []
        inspected_outcomes = cached_outcomes + list(live_outcomes)
        suppressed_ids: set[int] = set()
        additions: list[dict] = []
        for orig_item, is_explicit, status, result in inspected_outcomes:
            if result is not None:
                additions.append(result)
                if is_explicit:
                    suppressed_ids.add(id(orig_item))
            elif is_explicit and status == "invalid":
                # Confirmado al abrir la lista que la carpeta miente sobre la temporada (p. ej. 291 eps sin S02).
                suppressed_ids.add(id(orig_item))

        enriched = [{**item, "_suppressed": True} if id(item) in suppressed_ids else item for item in raw]
        enriched.extend(additions)
        nonzero_rejected = {reason: count for reason, count in rejected.items() if count}
        logger.debug(
            "Inspeccion profunda S%02d: dirs_raw=%d candidatos=%d cache_hits=%d "
            "verificados=%d suprimidos=%d descartados=%s",
            season,
            dirs_raw,
            len(candidates),
            len(cached_outcomes),
            len(additions),
            len(suppressed_ids),
            nonzero_rejected,
        )
        return enriched

    async def _inspect_partial_filelist(
        self, folder: dict, query: str, season: int, open_cids: set[str] | None = None
    ) -> dict | None:
        _, result = await self._inspect_partial_filelist_detailed(folder, query, season, open_cids)
        return result

    @staticmethod
    def _validate_season_videos(
        all_videos: list[dict], season: int, explicit_target: bool
    ) -> tuple[list[dict], list[dict], bool] | None:
        """Valida vídeos de una carpeta y devuelve (seleccionados, regulares, requiere_seleccion)."""
        if not all_videos:
            return None
        matching_regular: list[tuple[dict, list[int]]] = []
        matching_specials: list[dict] = []
        other_season_videos: list[dict] = []
        unmarked_videos: list[dict] = []

        for value in all_videos:
            name = str(value.get("name") or "")
            markers = episode_markers(name)
            if not markers:
                unmarked_videos.append(value)
                continue
            target_eps = [ep for s, ep in markers if s == season and ep != 0]
            has_other_season = any(s != season and s != 0 for s, _ in markers)
            has_special = any((s == season and ep == 0) or s == 0 for s, ep in markers)
            if target_eps and not has_other_season:
                matching_regular.append((value, target_eps))
            elif has_other_season:
                other_season_videos.append(value)
            elif has_special:
                matching_specials.append(value)
            else:
                unmarked_videos.append(value)

        if matching_regular:
            if explicit_target and other_season_videos:
                # Subcarpeta de temporada mezclada con otra temporada: usar selección de ficheros.
                pass
            elif explicit_target and unmarked_videos:
                # Permitir 1-2 extras/películas sin numerar dentro de una carpeta dedicada (p. ej. Evasion Final).
                if len(unmarked_videos) > 2 or len(unmarked_videos) * 5 > len(all_videos):
                    return None
            elif not explicit_target and not other_season_videos and unmarked_videos:
                # En raíz de temporada única sin otras temporadas: solo tolerar 1-2 extras sueltos si hay muchos eps.
                if len(unmarked_videos) > 2 or len(unmarked_videos) * 5 > len(all_videos):
                    return None

            covered: list[int] = []
            for _, eps in matching_regular:
                covered.extend(eps)
            unique_eps = sorted(set(covered))
            if season == 0:
                if len(unique_eps) < 1 or len(unique_eps) != len(covered):
                    return None
            elif (
                len(unique_eps) < 2
                or len(unique_eps) != len(covered)
                or unique_eps != list(range(1, unique_eps[-1] + 1))
            ):
                return None
            regular_files = [value for value, _ in matching_regular]
            selected_videos = regular_files + matching_specials
            needs_selection = bool(other_season_videos) or (not explicit_target and bool(unmarked_videos))
            return selected_videos, regular_files, needs_selection

        # Caso 2: dentro de una subcarpeta explícita ("Temporada 1") cuyos ficheros solo llevan
        # número de episodio ("01 - Érase una mudanza.mkv", "18 - Érase una derrama.avi").
        if explicit_target and not other_season_videos and len(all_videos) >= 2:
            numbered: list[tuple[int, dict]] = []
            for value in all_videos:
                match = _LEADING_EP_NUM_RE.match(str(value.get("name") or ""))
                if match:
                    numbered.append((int(match.group(1)), value))
            if len(numbered) >= 2 and len(numbered) * 10 >= len(all_videos) * 9 and len(numbered) <= 60:
                nums = sorted(num for num, _ in numbered)
                if len(set(nums)) == len(nums) and nums == list(range(nums[0], nums[-1] + 1)):
                    files = [value for _, value in numbered]
                    return files, files, False
        return None

    async def _inspect_partial_filelist_detailed(
        self, folder: dict, query: str, season: int, open_cids: set[str] | None = None
    ) -> tuple[str, dict | None]:
        users = folder.get("users")
        user = users.get("user", {}) if isinstance(users, dict) else {}
        cid = str(user.get("cid") or "")
        hub_url = str(user.get("hub_url") or "")
        root_path = str(folder.get("path") or "")
        if not cid or not hub_url or not root_path:
            return "unavailable", None

        try:
            async with self._filelist_session(cid, hub_url, root_path, open_cids) as (
                ready,
                restore_needed,
                original_path,
            ):
                if not ready:
                    return "unavailable", None
                items = await self._filelist_items(cid, root_path)

                def _non_junk_subdirs(listing: list[dict]) -> list[dict]:
                    out = []
                    for candidate in listing:
                        raw_type = candidate.get("type", {})
                        if not isinstance(raw_type, dict) or raw_type.get("id") != "directory":
                            continue
                        cname = str(candidate.get("name") or "")
                        if cname.lower() == "@eadir" or (season != 0 and _EXTRAS_NAME_RE.search(cname)):
                            continue
                        out.append(candidate)
                    return out

                # Si existe una subcarpeta de temporada (no Extras), se descarga esa ruta y no
                # la raiz completa (que podria contener otras temporadas).
                root_subdirs = _non_junk_subdirs(items)
                target = None
                for candidate in root_subdirs:
                    cname = str(candidate.get("name") or "")
                    if season_pattern(season).search(cname) and not is_multi_season_name(cname):
                        target = candidate
                        break

                target_path = str((target or folder).get("path") or root_path)
                fallback_names: list[str] = []
                if target:
                    fallback_names.append(str(target.get("name") or ""))
                    await self._change_filelist_directory(cid, target_path)
                    restore_needed[0] = restore_needed[0] or bool(original_path and original_path != target_path)
                    items = await self._filelist_items(cid, target_path)

                def _video_files(listing: list[dict]) -> list[dict]:
                    return [
                        value
                        for value in listing
                        if str(value.get("type", {}).get("id", "")) == "file"
                        and str(value.get("name") or "").lower().endswith(_VIDEO_EXTENSIONS)
                    ]

                all_videos = _video_files(items)
                # Descenso de 1 nivel extra si la subcarpeta de temporada solo contiene una
                # carpeta de calidad ("Temporada 11/1080p/").
                if target and not all_videos:
                    nested_dirs = _non_junk_subdirs(items)
                    if len(nested_dirs) == 1 and nested_dirs[0].get("path"):
                        target = nested_dirs[0]
                        target_path = str(target["path"])
                        fallback_names.append(str(target.get("name") or ""))
                        await self._change_filelist_directory(cid, target_path)
                        restore_needed[0] = restore_needed[0] or bool(original_path and original_path != target_path)
                        items = await self._filelist_items(cid, target_path)
                        all_videos = _video_files(items)

                validated = self._validate_season_videos(all_videos, season, explicit_target=target is not None)
                if validated is None:
                    logger.debug(
                        "Inspeccion S%02d sin coincidencia en %r (target=%r, subdirs=%s, videos=%d)",
                        season,
                        folder.get("name"),
                        target.get("name") if target else None,
                        [str(d.get("name") or "") for d in root_subdirs[:8]],
                        len(all_videos),
                    )
                    return "invalid", None
                videos, regular_videos, needs_selection = validated

                # Si estamos en la raíz (sin subcarpeta target) y existen subcarpetas dentro
                # (p. ej. "La que se avecina T11" con subcarpeta "Temporada 12", o "Extras"/"@eaDir"),
                # descargamos selectivamente solo los vídeos de la temporada pedida.
                has_subdirs = any(
                    isinstance(v.get("type"), dict) and v.get("type", {}).get("id") == "directory"
                    for v in items
                )
                use_selected = needs_selection or (target is None and has_subdirs)
                selected_files: list[dict[str, str | int]] = []
                if use_selected:
                    for value in videos:
                        tth = str(value.get("tth") or "")
                        size = int(float(value.get("size", 0) or 0))
                        name = str(value.get("name") or "")
                        if not tth or not name or size <= 0:
                            if needs_selection:
                                return "invalid", None
                            # Si solo era por subcarpetas sin mezcla de temporadas y falta TTH,
                            # degradamos a descarga de carpeta normal.
                            selected_files = []
                            use_selected = False
                            break
                        selected_files.append({"name": name, "size": size, "tth": tth})

                selected = target or folder
                folder_fallback = str(folder.get("name") or "")
                primary_fallback = " ".join(fb for fb in fallback_names if fb)
                suffix = self._common_technical_suffix(
                    [str(value.get("name") or "") for value in regular_videos],
                    primary_fallback,
                    folder_fallback,
                )
                base_name = self._clean_synthetic_season_base(str(folder.get("name") or ""), query)
                # Evitar repetir S06 ni duplicar etiquetas si la carpeta raíz ya declara temporada y resolución.
                if season_pattern(season).search(base_name) and not is_multi_season_name(base_name):
                    has_res = bool(_TECH_SUFFIX_EXTRACTORS[0][1].search(base_name))
                    extra = f" {suffix}" if suffix and not has_res else ""
                    display = f"{base_name}{extra}"
                else:
                    display = f"{base_name} S{season:02d}" + (f" {suffix}" if suffix else "")
                item_id = (
                    f"filelist:{cid}:{target_path}:s{season:02d}"
                    if use_selected
                    else f"filelist:{cid}:{target_path}"
                )
                selected_time = int(float(selected.get("time") or 0))
                if not selected_time:
                    video_times = [int(float(v.get("time") or 0)) for v in videos if int(float(v.get("time") or 0)) > 0]
                    selected_time = max(video_times) if video_times else int(float(folder.get("time") or 0))
                return "verified", {
                    **selected,
                    "id": item_id,
                    "name": str(selected.get("name") or folder.get("name") or query),
                    "path": target_path,
                    "users": folder.get("users"),
                    "hits": folder.get("hits", 1),
                    "time": selected_time,
                    "_verified_display": display,
                    "size": sum(int(float(value.get("size", 0) or 0)) for value in videos),
                    "type": {"id": "bundle", "files": len(videos)},
                    "_download_via_filelist": not use_selected,
                    "_selected_files": selected_files,
                }
        except (AirDCError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            logger.debug("No se pudo inspeccionar la carpeta %r: %s", folder.get("name"), exc)
            return "unavailable", None

    async def _wait_filelist(self, cid: str, expected_path: str | None = None) -> bool:
        deadline = time.monotonic() + self.settings.season_inspect_timeout
        while time.monotonic() < deadline:
            response = await self.http.get(
                f"{self.settings.airdcpp_url}/api/v1/filelists/{cid}", headers=self.headers
            )
            response.raise_for_status()
            data = response.json()
            state_id = data.get("state", {}).get("id")
            if state_id in {"failed", "download_failed"} or data.get("error"):
                return False
            location = data.get("location") or {}
            if state_id == "loaded" and (
                not expected_path or str(location.get("path") or "") == expected_path
            ):
                return True
            await asyncio.sleep(0.2)
        return False

    async def _filelist_path(self, cid: str) -> str:
        response = await self.http.get(f"{self.settings.airdcpp_url}/api/v1/filelists/{cid}", headers=self.headers)
        response.raise_for_status()
        return str((response.json().get("location") or {}).get("path") or "")

    async def _change_filelist_directory(self, cid: str, path: str) -> None:
        response = await self.http.post(
            f"{self.settings.airdcpp_url}/api/v1/filelists/{cid}/directory",
            json={"list_path": path},
            headers=self.headers,
        )
        response.raise_for_status()
        if not await self._wait_filelist(cid, path):
            raise AirDCError(f"La lista {cid} no cargó la ruta {path!r}")

    async def _filelist_items(self, cid: str, expected_path: str | None = None) -> list[dict]:
        response = await self.http.get(
            f"{self.settings.airdcpp_url}/api/v1/filelists/{cid}/items/0/1000", headers=self.headers
        )
        response.raise_for_status()
        data = response.json()
        actual_path = str(data.get("list_path") or "")
        if expected_path and actual_path and actual_path != expected_path:
            raise AirDCError(f"La lista {cid} devolvió {actual_path!r} en lugar de {expected_path!r}")
        return list(data.get("items", []))

    @staticmethod
    def _safe_target_name(name: str) -> str:
        cleaned = " ".join(_INVALID_FILENAME_CHARS_RE.sub(" ", name).split()).strip(".")
        return cleaned or "download"

    async def download(self, release: SearchResult) -> str:
        if release.selected_files:
            return await self._download_selected_files(release)
        if release.download_via_filelist:
            return await self._download_filelist_directory(release)
        return await self._search_and_download(release)

    async def _download_selected_files(self, release: SearchResult) -> str:
        """Crea un unico bundle con los episodios elegidos de una carpeta multitemporada."""
        if not release.source_cid or not release.source_hub_url:
            raise AirDCError("Faltan datos de origen para descargar la temporada seleccionada")
        target_directory = f"{self.settings.save_path.rstrip('/')}/"
        try:
            response = await self.http.post(
                f"{self.settings.airdcpp_url}/api/v1/queue/bundles/directory",
                json={
                    "user": {"cid": release.source_cid, "hub_url": release.source_hub_url},
                    "target_name": self._safe_target_name(release.name),
                    "target_directory": target_directory,
                    "priority": 3,
                    "files": [
                        {**value, "priority": 3}
                        for value in release.selected_files
                    ],
                },
                headers=self.headers,
            )
            response.raise_for_status()
            data = response.json()
            bundle = data.get("bundle") or {}
            if bundle.get("id") is None:
                raise AirDCError(str(data.get("error") or "AirDC++ no devolvio el bundle creado"))
            return str(bundle["id"])
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise AirDCError(f"No se pudo iniciar la descarga selectiva: {exc}") from exc

    async def _download_filelist_directory(self, release: SearchResult) -> str:
        if not all((release.source_path, release.source_cid, release.source_hub_url)):
            raise AirDCError("Faltan datos de origen para descargar la carpeta validada")
        target_directory = f"{self.settings.save_path.rstrip('/')}/"
        try:
            response = await self.http.post(
                f"{self.settings.airdcpp_url}/api/v1/filelists/directory_downloads",
                json={
                    "user": {"cid": release.source_cid, "hub_url": release.source_hub_url},
                    "list_path": release.source_path,
                    "target_name": self._safe_target_name(release.name),
                    "target_directory": target_directory,
                    "priority": 3,
                },
                headers=self.headers,
            )
            response.raise_for_status()
            download_id = str(response.json()["id"])
            deadline = time.monotonic() + self.settings.download_search_timeout
            while time.monotonic() < deadline:
                current = await self.http.get(
                    f"{self.settings.airdcpp_url}/api/v1/filelists/directory_downloads/{download_id}",
                    headers=self.headers,
                )
                current.raise_for_status()
                data = current.json()
                bundle = (data.get("queue_info") or {}).get("bundle") or {}
                if bundle.get("id") is not None:
                    return str(bundle["id"])
                state = data.get("state")
                state_id = state.get("id") if isinstance(state, dict) else state
                if state_id == "failed" or data.get("error"):
                    raise AirDCError(str(data.get("error") or "AirDC++ rechazó la carpeta"))
                await asyncio.sleep(0.2)
            raise AirDCError("AirDC++ no terminó de preparar la carpeta a tiempo")
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AirDCError(f"No se pudo iniciar la descarga de la carpeta: {exc}") from exc

    async def _search_and_download(self, release: SearchResult) -> str:
        async with self.search_semaphore:
            instance_id = None
            try:
                created = await self.http.post(
                    f"{self.settings.airdcpp_url}/api/v1/search", json={}, headers=self.headers
                )
                created.raise_for_status()
                instance_id = created.json()["id"]
                hub_query: dict[str, object] = (
                    {"pattern": release.tth, "file_type": "tth"}
                    if release.tth
                    else {"pattern": release.source_name or release.name}
                )
                hub_response = await self.http.post(
                    f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}/hub_search",
                    json={"query": hub_query, "hub_urls": []},
                    headers=self.headers,
                )
                hub_response.raise_for_status()
                queue_wait = self._hub_search_queue_wait(hub_response, self.settings.download_search_timeout)
                if queue_wait > 0:
                    logger.debug("Descarga en cola por intervalo del hub: esperando %.2fs", queue_wait)
                    await asyncio.sleep(queue_wait)
                deadline = time.monotonic() + self.settings.download_search_timeout
                selected = None
                expected_name = normalize_text(release.source_name or release.name)
                while time.monotonic() < deadline and selected is None:
                    await asyncio.sleep(self.settings.search_poll_interval)
                    response = await self.http.get(
                        f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}/results/0/{self.settings.search_max_results}",
                        headers=self.headers,
                    )
                    response.raise_for_status()
                    tth_fallback = None
                    for item in response.json():
                        user = item.get("users", {}).get("user", {}) if isinstance(item.get("users"), dict) else {}
                        source_matches = (
                            (not release.source_cid or user.get("cid") == release.source_cid)
                            and (not release.source_path or item.get("path") == release.source_path)
                        )
                        tth_matches = bool(release.tth and item.get("tth") == release.tth)
                        if source_matches and (
                            tth_matches
                            or (
                                int(float(item.get("size", 0))) == release.size
                                and normalize_text(item.get("name", "")) == expected_name
                            )
                        ):
                            selected = item
                            break
                        if tth_matches and tth_fallback is None:
                            tth_fallback = item
                    if selected is None and tth_fallback is not None:
                        selected = tth_fallback
                if not selected:
                    raise AirDCError("No se encontró una fuente exacta para la descarga")
                target_name = self._safe_target_name(release.name)
                selected_name = str(selected.get("name") or "")
                selected_type = selected.get("type")
                is_file = (
                    selected_type.get("id") == "file" if isinstance(selected_type, dict) else selected_type == "file"
                )
                if is_file and "." in selected_name:
                    ext = "." + selected_name.rsplit(".", 1)[1]
                    if len(ext) <= 6 and not target_name.lower().endswith(ext.lower()):
                        target_name += ext
                response = await self.http.post(
                    f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}/results/{selected['id']}/download",
                    json={
                        "priority": 3,
                        "target_directory": f"{self.settings.save_path.rstrip('/')}/",
                        "target_name": target_name,
                    },
                    headers=self.headers,
                )
                response.raise_for_status()
                return str(response.json()["bundle_info"]["id"])
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                raise AirDCError(f"No se pudo iniciar la descarga: {exc}") from exc
            finally:
                if instance_id is not None:
                    try:
                        await self.http.delete(
                            f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}", headers=self.headers
                        )
                    except httpx.HTTPError:
                        pass

    async def remove_bundle(self, bundle_id: str, delete_files: bool = False) -> None:
        # La API de AirDC++ retira la entrada de la cola. El bridge nunca borra el path directamente.
        try:
            response = await self.http.post(
                f"{self.settings.airdcpp_url}/api/v1/queue/bundles/{bundle_id}/remove",
                json={"remove_finished": bool(delete_files and self.settings.allow_file_delete)},
                headers=self.headers,
            )
        except httpx.HTTPError as exc:
            raise AirDCError(f"No se pudo retirar el bundle {bundle_id}: {exc}") from exc
        if response.status_code not in {200, 204, 404}:
            raise AirDCError(f"AirDC++ rechazó la retirada del bundle {bundle_id}: HTTP {response.status_code}")

    async def open_filelist_location(self, release: SearchResult) -> str:
        """Abre o mueve la lista remota y devuelve su ruta en el Web UI."""
        if not self.settings.airdcpp_web_url:
            raise AirDCError("AIRDCPP_WEB_URL no está configurada")
        source_cid = release.source_cid
        source_hub_url = release.source_hub_url
        source_path = release.source_path
        if not source_cid or not source_hub_url or not source_path:
            raise AirDCError("El resultado no contiene una ubicación navegable en AirDC++")

        path = source_path
        if release.item_type == "file":
            path = path.rsplit("/", 1)[0] + "/"
        async with self._filelist_lock(source_cid):
            try:
                response = await self.http.get(f"{self.settings.airdcpp_url}/api/v1/filelists", headers=self.headers)
                response.raise_for_status()
                is_open = any(str(item.get("id")) == source_cid for item in response.json())
                if is_open:
                    await self._change_filelist_directory(source_cid, path)
                else:
                    response = await self.http.post(
                        f"{self.settings.airdcpp_url}/api/v1/filelists",
                        json={
                            "user": {"cid": source_cid, "hub_url": source_hub_url},
                            "directory": path,
                        },
                        headers=self.headers,
                    )
                    response.raise_for_status()
                    if not await self._wait_filelist(source_cid, path):
                        raise AirDCError(f"La lista {source_cid} no cargó la ruta {path!r}")
            except httpx.HTTPError as exc:
                raise AirDCError(f"No se pudo abrir la carpeta en AirDC++: {exc}") from exc

        cid = urllib.parse.quote(source_cid, safe="")
        return f"{self.settings.airdcpp_web_url}/filelists/session/{cid}"
