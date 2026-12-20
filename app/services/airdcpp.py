import asyncio
import base64
import hashlib
import logging
import re
import time
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from app.config import Settings
from app.models import SearchResult
from app.utils.text import detect_languages, episode_marker, normalize_text, season_pattern

logger = logging.getLogger(__name__)
_VIDEO_EXTENSIONS = (".mkv", ".avi", ".mp4", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg")
_SEP_RE = re.compile(r"[ ._-]+")
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_TECH_SUFFIX_EXTRACTORS = (
    ("resolution", re.compile(r"\b(2160p|4k|1080p|1080i|720p|576p|480p)\b", re.I)),
    (
        "source",
        re.compile(r"\b(AMZN[ ._-]*)?(WEB[ ._-]?DL|WEBRIP|BLU[ ._-]?RAY|BDRIP|BRRIP|REMUX|DVDRIP|HDTV)\b", re.I),
    ),
    ("audio", re.compile(r"\b(EAC3|DDP|DD|AC3|DTS|AAC|TRUEHD|ATMOS)(?:[ ._-]*\d[ .]?\d)?\b", re.I)),
    ("codec", re.compile(r"\b(HEVC|H[ .]?265|H[ .]?264|AVC|X265|X264)\b", re.I)),
)


class AirDCError(RuntimeError):
    pass


@dataclass
class _FilelistLockEntry:
    lock: asyncio.Lock
    users: int = 0


class AirDCClient:
    def __init__(self, http: httpx.AsyncClient, settings: Settings):
        self.http = http
        self.settings = settings
        token = base64.b64encode(
            f"{settings.airdcpp_user}:{settings.airdcpp_pass.get_secret_value()}".encode()
        ).decode()
        self._headers = {"Authorization": f"Basic {token}"}
        self.search_semaphore = asyncio.Semaphore(settings.airdcpp_max_active_searches)
        self._filelist_locks_guard = asyncio.Lock()
        self._filelist_locks: dict[str, _FilelistLockEntry] = {}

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
        self, variants: list[str], season: int | None = None, extensions: tuple[str, ...] = ()
    ) -> list[SearchResult]:
        collected: dict[str, SearchResult] = {}
        async with self.search_semaphore:
            for variant in variants:
                for result in await self._search_once(variant, season, extensions):
                    existing = collected.get(result.release_id)
                    if not existing or len(result.name) > len(existing.name):
                        collected[result.release_id] = result
                if collected:
                    break
        return list(collected.values())

    async def _search_once(self, query: str, season: int | None, extensions: tuple[str, ...]) -> list[SearchResult]:
        instance_id: str | int | None = None
        try:
            response = await self.http.post(f"{self.settings.airdcpp_url}/api/v1/search", json={}, headers=self.headers)
            response.raise_for_status()
            instance_id = response.json()["id"]
            assert instance_id is not None
            query_data: dict[str, object] = {"pattern": query}
            if season is not None:
                # Los ficheros descendientes permiten demostrar que una carpeta
                # generica contiene realmente la temporada solicitada.
                query_data.update(size_min=50 * 1024 * 1024)

            inspected_folders: set[tuple[str, str]] = set()
            if season is not None:
                # En una busqueda amplia, los episodios individuales pueden
                # agotar el limite de resultados del protocolo ADC y ocultar la
                # carpeta que contiene la temporada. AirDC permite pedir solo
                # directorios, que son los candidatos mas utiles para Sonarr.
                directory_query = {**query_data, "file_type": "directory"}
                dir_raw = await self._collect_search_results(instance_id, directory_query)
                raw = await self._inspect_ambiguous_season_folders(dir_raw, query, season, inspected_folders)
                converted = self._convert_results(raw, query, season, extensions)
                if converted:
                    logger.info(
                        "Temporada S%02d resuelta priorizando carpetas: resultados=%d",
                        season,
                        len(converted),
                    )
                    return converted
                if dir_raw and len(inspected_folders) < self.settings.season_inspect_max:
                    # El hub soportó file_type="directory" y ya inspeccionamos todas
                    # las carpetas candidatas; evitar un segundo hub_search evita
                    # chocar con el anti-flood del hub durante todo search_timeout.
                    return []

            raw = await self._collect_search_results(instance_id, query_data)
            if season is not None:
                raw = await self._inspect_ambiguous_season_folders(raw, query, season, inspected_folders)
            return self._convert_results(raw, query, season, extensions)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise AirDCError(f"Falló la búsqueda '{query}': {exc}") from exc
        finally:
            if instance_id is not None:
                try:
                    await self.http.delete(
                        f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}", headers=self.headers
                    )
                except httpx.HTTPError:
                    logger.warning("No se pudo eliminar la búsqueda AirDC++ %s", instance_id)

    async def search_directories(self, pattern: str) -> list[dict]:
        """Busca solo carpetas y devuelve los resultados crudos de AirDC++.

        Se usa para música: un álbum es una carpeta y su ruta (con el artista en
        una carpeta superior) se necesita para validar y nombrar el resultado.
        """
        async with self.search_semaphore:
            instance_id: str | int | None = None
            try:
                response = await self.http.post(
                    f"{self.settings.airdcpp_url}/api/v1/search", json={}, headers=self.headers
                )
                response.raise_for_status()
                created_id: str | int = response.json()["id"]
                instance_id = created_id
                return await self._collect_search_results(created_id, {"pattern": pattern, "file_type": "directory"})
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                raise AirDCError(f"Falló la búsqueda '{pattern}': {exc}") from exc
            finally:
                if instance_id is not None:
                    try:
                        await self.http.delete(
                            f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}", headers=self.headers
                        )
                    except httpx.HTTPError:
                        logger.warning("No se pudo eliminar la búsqueda AirDC++ %s", instance_id)

    async def open_filelist_ids(self) -> set[str] | None:
        try:
            response = await self.http.get(f"{self.settings.airdcpp_url}/api/v1/filelists", headers=self.headers)
            response.raise_for_status()
            return {str(value.get("id")) for value in response.json() if value.get("id") is not None}
        except (httpx.HTTPError, ValueError):
            return None

    async def folder_items(self, folder: dict, open_cids: set[str] | None = None) -> list[dict] | None:
        """Lista el contenido de una carpeta remota con una lista parcial.

        Reutiliza la lista si ya está abierta (y la deja en su ruta original) o
        abre una parcial solo de esa carpeta y la cierra al terminar. Devuelve
        None si no se puede inspeccionar.
        """
        users = folder.get("users")
        user = users.get("user", {}) if isinstance(users, dict) else {}
        cid = str(user.get("cid") or "")
        hub_url = str(user.get("hub_url") or "")
        root_path = str(folder.get("path") or "")
        if not cid or not hub_url or not root_path:
            return None
        async with self._filelist_lock(cid):
            opened = False
            original_path = ""
            try:
                if open_cids is None:
                    open_cids = await self.open_filelist_ids() or set()
                is_open = cid in open_cids
                if is_open:
                    if not await self._wait_filelist(cid):
                        return None
                    original_path = await self._filelist_path(cid)
                    if original_path != root_path:
                        await self._change_filelist_directory(cid, root_path)
                else:
                    response = await self.http.post(
                        f"{self.settings.airdcpp_url}/api/v1/filelists",
                        json={"user": {"cid": cid, "hub_url": hub_url}, "directory": root_path},
                        headers=self.headers,
                    )
                    if response.status_code == 409:
                        return None
                    response.raise_for_status()
                    opened = True
                    if not await self._wait_filelist(cid, root_path):
                        return None
                return await self._filelist_items(cid, root_path)
            except (AirDCError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                logger.info("No se pudo inspeccionar la carpeta %r: %s", folder.get("name"), exc)
                return None
            finally:
                if opened:
                    try:
                        await self.http.delete(
                            f"{self.settings.airdcpp_url}/api/v1/filelists/{cid}", headers=self.headers
                        )
                    except httpx.HTTPError:
                        logger.warning("No se pudo cerrar la lista parcial %s", cid)
                elif original_path and original_path != root_path:
                    try:
                        await self._change_filelist_directory(cid, original_path)
                    except (AirDCError, httpx.HTTPError):
                        logger.warning("No se pudo restaurar la lista cid=%s en %r", cid, original_path)

    async def _collect_search_results(self, instance_id: str | int, query_data: dict[str, object]) -> list[dict]:
        response = await self.http.post(
            f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}/hub_search",
            json={"query": query_data, "hub_urls": []},
            headers=self.headers,
        )
        response.raise_for_status()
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
                matches_season = bool(season_re.search(normalized_name))
                if not item.get("_verified_display") and not matches_season:
                    display_name = verified_folders.get(str(item.get("id")), "")
                    if not display_name:
                        continue
                elif matches_season:
                    explicit_seasons += 1
            if not season_re and extensions and item_type == "file" and not name.lower().endswith(extensions):
                continue
            tth = item.get("tth")
            users = item.get("users")
            user_count = len(users) if isinstance(users, list | dict) else int(users or 0)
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
            logger.info(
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
        videos_by_cid: dict[str, list[tuple[dict, str, tuple[int, int]]]] = {}
        for child in raw:
            raw_type = child.get("type", "file")
            item_type = str(raw_type.get("id", "file") if isinstance(raw_type, dict) else raw_type)
            name = str(child.get("name") or "")
            if item_type != "file" or not name.lower().endswith(_VIDEO_EXTENSIONS):
                continue
            marker = episode_marker(name)
            if marker is None:
                continue
            user = child.get("users", {}).get("user", {}) if isinstance(child.get("users"), dict) else {}
            cid = str(user.get("cid") or "")
            if cid:
                videos_by_cid.setdefault(cid, []).append((child, str(child.get("path") or "").casefold(), marker))

        season_re = season_pattern(season)
        verified: dict[str, str] = {}
        for folder in raw:
            raw_type = folder.get("type", "directory")
            item_type = str(raw_type.get("id", "directory") if isinstance(raw_type, dict) else raw_type)
            if item_type not in {"directory", "bundle"}:
                continue
            folder_name = str(folder.get("name") or "")
            if not folder_name or season_re.search(normalize_text(folder_name)):
                continue
            user = folder.get("users", {}).get("user", {}) if isinstance(folder.get("users"), dict) else {}
            cid = str(user.get("cid") or "")
            prefix = str(folder.get("path") or "").casefold()
            if not cid or not prefix:
                continue
            descendants = [
                (child, marker)
                for child, path, marker in videos_by_cid.get(cid, ())
                if path.startswith(prefix)
            ]
            if not descendants or any(marker[0] != season for _, marker in descendants):
                continue
            episodes = sorted({marker[1] for _, marker in descendants if marker[1] != 0})
            if len(episodes) < 2 or episodes != list(range(1, episodes[-1] + 1)):
                continue
            declared_files = int(raw_type.get("files", 0) or 0) if isinstance(raw_type, dict) else 0
            child_size = sum(int(float(child.get("size", 0) or 0)) for child, _ in descendants)
            folder_size = int(float(folder.get("size", 0) or 0))
            coverage = child_size / folder_size if folder_size else 0
            if declared_files != len(descendants) and coverage < 0.98:
                continue
            suffix = AirDCClient._common_technical_suffix([str(child.get("name") or "") for child, _ in descendants])
            display = f"{folder_name} S{season:02d}"
            if suffix:
                display += f" {suffix}"
            verified[str(folder.get("id"))] = display
        return verified

    @staticmethod
    def _common_technical_suffix(names: list[str], fallback_name: str = "") -> str:
        common: list[str] = []
        for kind, pattern in _TECH_SUFFIX_EXTRACTORS:
            values = []
            for name in names:
                match = pattern.search(name)
                values.append(_SEP_RE.sub(" ", match.group(0)).strip() if match else "")
            chosen = ""
            if values and values[0]:
                first_norm = normalize_text(values[0])
                if all(normalize_text(value) == first_norm for value in values[1:]):
                    chosen = values[0]
            if not chosen and fallback_name:
                fb_match = pattern.search(fallback_name)
                if fb_match:
                    chosen = _SEP_RE.sub(" ", fb_match.group(0)).strip()
            if chosen:
                if kind == "resolution" and chosen.lower() == "4k":
                    chosen = "2160p"
                common.append(chosen)
        languages = [set(detect_languages(name)) for name in names]
        shared = set.intersection(*languages) if languages else set()
        if not shared and fallback_name:
            shared = set(detect_languages(fallback_name))
        if "Spanish" in shared:
            common.append("SPANISH")
        if "English" in shared:
            common.append("ENGLISH")
        return " ".join(common)

    async def _inspect_ambiguous_season_folders(
        self,
        raw: list[dict],
        query: str,
        season: int,
        inspected_folders: set[tuple[str, str]] | None = None,
    ) -> list[dict]:
        """Inspecciona listas parciales solo cuando la respuesta no demuestra el contenido."""
        already_verified = self._verified_season_folders(raw, season)
        seen_folders = inspected_folders if inspected_folders is not None else set()
        candidates: list[dict] = []
        candidate_cids: set[str] = set()
        for item in raw:
            raw_type = item.get("type", {})
            if not isinstance(raw_type, dict) or raw_type.get("id") != "directory":
                continue
            if str(item.get("id")) in already_verified or season_pattern(season).search(str(item.get("name") or "")):
                continue
            if int(float(item.get("size", 0) or 0)) < 100 * 1024 * 1024:
                continue
            if int(raw_type.get("files", 0) or 0) < 2:
                continue
            users = item.get("users")
            user = users.get("user", {}) if isinstance(users, dict) else {}
            cid = str(user.get("cid") or "")
            folder_path = str(item.get("path") or "")
            if not cid or cid in candidate_cids or (cid, folder_path) in seen_folders:
                continue
            seen_folders.add((cid, folder_path))
            candidate_cids.add(cid)
            candidates.append(item)
            if len(candidates) >= self.settings.season_inspect_max:
                break

        semaphore = asyncio.Semaphore(self.settings.season_inspect_concurrency)
        open_cids: set[str] | None = None
        if candidates:
            try:
                existing = await self.http.get(f"{self.settings.airdcpp_url}/api/v1/filelists", headers=self.headers)
                existing.raise_for_status()
                open_cids = {str(value.get("id")) for value in existing.json() if value.get("id") is not None}
            except (httpx.HTTPError, ValueError):
                open_cids = None

        async def inspect(item: dict) -> dict | None:
            async with semaphore:
                return await self._inspect_partial_filelist(item, query, season, open_cids)

        enriched = list(raw)
        inspected_results = await asyncio.gather(*(inspect(item) for item in candidates))
        enriched.extend(result for result in inspected_results if result)
        logger.info(
            "Inspeccion profunda S%02d: candidatos=%d verificados=%d",
            season,
            len(candidates),
            sum(result is not None for result in inspected_results),
        )
        return enriched

    async def _inspect_partial_filelist(
        self, folder: dict, query: str, season: int, open_cids: set[str] | None = None
    ) -> dict | None:
        users = folder.get("users")
        user = users.get("user", {}) if isinstance(users, dict) else {}
        cid = str(user.get("cid") or "")
        hub_url = str(user.get("hub_url") or "")
        root_path = str(folder.get("path") or "")
        if not cid or not hub_url or not root_path:
            return None

        async with self._filelist_lock(cid):
            opened = False
            original_path = ""
            restore_needed = False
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
                        return None
                    original_path = await self._filelist_path(cid)
                    if original_path != root_path:
                        await self._change_filelist_directory(cid, root_path)
                        restore_needed = True
                    logger.info(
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
                        return None
                    response.raise_for_status()
                    opened = True
                    if not await self._wait_filelist(cid, root_path):
                        return None
                items = await self._filelist_items(cid, root_path)

                # Si existe una subcarpeta de temporada, se descarga esa ruta y no
                # la raiz completa (que podria contener otras temporadas).
                target = None
                for candidate in items:
                    raw_type = candidate.get("type", {})
                    if (
                        isinstance(raw_type, dict)
                        and raw_type.get("id") == "directory"
                        and season_pattern(season).search(str(candidate.get("name") or ""))
                    ):
                        target = candidate
                        break
                target_path = str((target or folder).get("path") or root_path)
                if target:
                    await self._change_filelist_directory(cid, target_path)
                    restore_needed = restore_needed or bool(original_path and original_path != target_path)
                    items = await self._filelist_items(cid, target_path)

                all_videos = [
                    value
                    for value in items
                    if str(value.get("type", {}).get("id", "")) == "file"
                    and str(value.get("name") or "").lower().endswith(_VIDEO_EXTENSIONS)
                ]
                marked = [(value, episode_marker(str(value.get("name") or ""))) for value in all_videos]
                mixed_root = False
                if not target:
                    mixed_root = any(marker is not None and marker[0] != season for _, marker in marked)
                    marked = [(value, marker) for value, marker in marked if marker is not None and marker[0] == season]
                if any(marker is None or marker[0] != season for _, marker in marked):
                    return None
                regular_marked = [(value, marker) for value, marker in marked if marker is not None and marker[1] != 0]
                episodes = sorted({marker[1] for _, marker in regular_marked if marker is not None})
                if (
                    len(regular_marked) < 2
                    or len(episodes) != len(regular_marked)
                    or episodes != list(range(1, episodes[-1] + 1))
                ):
                    return None
                videos = [value for value, _ in marked]
                selected_files: list[dict[str, str | int]] = []
                if mixed_root:
                    for value in videos:
                        tth = str(value.get("tth") or "")
                        size = int(float(value.get("size", 0) or 0))
                        name = str(value.get("name") or "")
                        if not tth or not name or size <= 0:
                            return None
                        selected_files.append({"name": name, "size": size, "tth": tth})
                selected = target or folder
                fallback_name = str(target.get("name") or "") if target else ""
                suffix = self._common_technical_suffix(
                    [str(value.get("name") or "") for value, _ in regular_marked], fallback_name
                )
                display = f"{folder.get('name') or query} S{season:02d}" + (f" {suffix}" if suffix else "")
                return {
                    **selected,
                    "id": f"filelist:{cid}:{target_path}",
                    "name": str(selected.get("name") or folder.get("name") or query),
                    "path": target_path,
                    "users": folder.get("users"),
                    "hits": folder.get("hits", 1),
                    "time": selected.get("time", folder.get("time", 0)),
                    "_verified_display": display,
                    "size": sum(int(float(value.get("size", 0) or 0)) for value in videos),
                    "type": {"id": "bundle", "files": len(videos)},
                    "_download_via_filelist": not mixed_root,
                    "_selected_files": selected_files,
                }
            except (AirDCError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                logger.info("No se pudo inspeccionar la carpeta %r: %s", folder.get("name"), exc)
                return None
            finally:
                if opened:
                    try:
                        await self.http.delete(
                            f"{self.settings.airdcpp_url}/api/v1/filelists/{cid}", headers=self.headers
                        )
                    except httpx.HTTPError:
                        logger.warning("No se pudo cerrar la lista parcial %s", cid)
                elif restore_needed and original_path:
                    try:
                        await self._change_filelist_directory(cid, original_path)
                        logger.info("Lista cid=%s restaurada en %r", cid, original_path)
                    except (AirDCError, httpx.HTTPError):
                        logger.warning("No se pudo restaurar la lista cid=%s en %r", cid, original_path)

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
                response = await self.http.post(
                    f"{self.settings.airdcpp_url}/api/v1/search/{instance_id}/results/{selected['id']}/download",
                    json={"priority": 3, "target_directory": f"{self.settings.save_path.rstrip('/')}/"},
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
