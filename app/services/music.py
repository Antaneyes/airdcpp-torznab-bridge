"""Búsqueda de álbumes para Lidarr (Torznab ``t=music``).

Flujo:

1. Variantes de consulta ("artista álbum", "álbum" si no es demasiado genérico, y
   versiones sin tildes) buscando solo carpetas en AirDC++.
2. Filtro: el álbum debe estar en el nombre de la carpeta con límites de palabra;
   el artista, en el nombre o en una carpeta superior de la ruta. Se descartan
   vídeos, discografías (si se pidió un álbum) y tamaños imposibles.
3. Si el nombre no declara el códec, se inspecciona la lista parcial de la carpeta
   (hasta ``MUSIC_INSPECT_MAX`` candidatas) para contar pistas y obtener el códec.
4. Cada resultado lleva un nombre sintético "Artista - Álbum (Año) [Códec]" y se
   descarga como carpeta exacta por la lista de ficheros del usuario de origen.
"""

import asyncio
import hashlib
import logging
import time

from app.config import Settings
from app.models import SearchResult
from app.services.airdcpp import AirDCClient
from app.services.cache import AsyncTTLCache
from app.services.database import Repository
from app.utils.music import (
    album_match_position,
    artist_matches,
    codec_from_files,
    codec_in_name,
    display_name,
    looks_like_discography,
    looks_like_video,
    loose_words,
    path_segments,
    query_matches,
)
from app.utils.text import normalize_text, strip_diacritics

MIN_ALBUM_SIZE = 5 * 1024 * 1024
MAX_ALBUM_SIZE = 20 * 1024 * 1024 * 1024
_GENERIC_PARENT_DIRS = frozenset(
    {
        "music",
        "musica",
        "muzik",
        "audio",
        "flac",
        "mp3",
        "lossless",
        "albums",
        "album",
        "discos",
        "studio",
        "artistas",
        "artists",
        "discografia",
        "discografias",
        "discography",
        "bandas sonoras",
        "soundtracks",
        "soundtrack",
        "ost",
        "bso",
        "conciertos",
        "rock",
        "metal",
        "pop",
        "jazz",
        "redacted",
        "downloads",
        "descargas",
        "share",
        "shared",
        "media",
        "torrent",
        "torrents",
        "airdcpp",
        "dc",
    }
)
_EXCLUDED_MUSIC_PATH_SEGMENTS = frozenset(
    {
        "covers",
        "artwork",
        "scans",
        "booklet",
        "eadir",
        "comics",
        "lectura",
        "libros",
        "manga",
        "juegos",
        "games",
        "conciertos",
        "programas",
        "karaokekanta",
    }
)
logger = logging.getLogger(__name__)


class MusicSearchService:
    def __init__(
        self,
        airdcpp: AirDCClient,
        repository: Repository,
        cache: AsyncTTLCache[list[SearchResult]],
        settings: Settings,
    ):
        self.airdcpp = airdcpp
        self.repository = repository
        self.cache = cache
        self.settings = settings

    @staticmethod
    def _clean_search_term(value: str) -> list[str]:
        """Limpia barras y separadores que rompen la búsqueda ADC (p. ej. AC/DC -> ACDC, AC DC)."""
        cleaned = " ".join(value.replace("/", " ").replace("\\", " ").split())
        if "/" in value:
            compact = " ".join(value.replace("/", "").replace("\\", "").split())
            return [compact, cleaned] if compact != cleaned else [cleaned]
        return [cleaned]

    @staticmethod
    def variants(query: str | None, artist: str | None, album: str | None) -> list[str]:
        candidates: list[str] = []
        if artist and album:
            for clean_artist in MusicSearchService._clean_search_term(artist):
                for clean_album in MusicSearchService._clean_search_term(album):
                    candidates.append(f"{clean_artist} {clean_album}")
            # Solo el álbum encuentra carpetas "Álbum (Año)" bajo "Artista/" en
            # clientes que comparan los términos con el nombre y no con la ruta.
            # Un título corto ("Ten", "21") devolvería demasiado ruido.
            album_words = loose_words(album)
            if len(album_words) >= 2 or len("".join(album_words)) >= 6:
                candidates.extend(MusicSearchService._clean_search_term(album))
        elif album:
            candidates.extend(MusicSearchService._clean_search_term(album))
        elif artist:
            candidates.extend(MusicSearchService._clean_search_term(artist))
        if query and not candidates:
            candidates.extend(MusicSearchService._clean_search_term(query))
        variants: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            for variant in (candidate, strip_diacritics(candidate)):
                key = " ".join(variant.casefold().split())
                if key and key not in seen:
                    seen.add(key)
                    variants.append(variant)
        return variants

    async def search(
        self,
        query: str | None,
        artist: str | None,
        album: str | None,
        *,
        max_variants: int | None = None,
        background: bool = False,
    ) -> list[SearchResult]:
        started = time.monotonic()
        artist = (artist or "").strip() or None
        album = (album or "").strip() or None
        query = (query or "").strip() or None
        variant_limit = self.settings.search_max_variants if max_variants is None else max_variants
        selected = self.variants(query, artist, album)[:variant_limit]
        if not selected:
            return []
        key = "music|" + "|".join(normalize_text(value or "") for value in (artist, album, query))
        executed = False
        variants_tried = 0

        async def perform() -> list[SearchResult]:
            nonlocal executed, variants_tried
            executed = True
            accepted: dict[tuple[str, str], tuple[int, dict]] = {}
            for position, variant in enumerate(selected, start=1):
                variants_tried = position
                raw = (
                    await self.airdcpp.search_directories(variant, background=True)
                    if background
                    else await self.airdcpp.search_directories(variant)
                )
                scored = self.filter_and_score(raw, query, artist, album)
                for score, item in scored:
                    location = self._location(item)
                    if location not in accepted or score > accepted[location][0]:
                        accepted[location] = (score, item)
                enough = len(accepted) >= self.settings.search_min_accepted_results
                logger.debug(
                    "Musica variante %d/%d query=%r raw=%d validos=%d acumulados=%d decision=%s",
                    position,
                    len(selected),
                    variant,
                    len(raw),
                    len(scored),
                    len(accepted),
                    "detener" if enough else "continuar",
                )
                if enough:
                    break
            ranked = sorted(accepted.values(), key=lambda entry: (-entry[0], -int(float(entry[1].get("size", 0)))))
            results = await self._build_results([item for _, item in ranked], query, artist)
            await self.repository.save_releases(results)
            return results

        results = await self.cache.get_or_create(key, perform)
        elapsed = time.monotonic() - started
        label = " - ".join(part for part in (artist, album) if part) or query or ""
        source_info = f"{variants_tried}/{len(selected)} variantes" if executed else "caché"
        noun = "resultado" if len(results) == 1 else "resultados"
        logger.info("Búsqueda Música %r -> %d %s (%s, %.1fs)", label, len(results), noun, source_info, elapsed)
        return results

    @staticmethod
    def _location(item: dict) -> tuple[str, str]:
        users = item.get("users")
        user = users.get("user", {}) if isinstance(users, dict) else {}
        return str(user.get("cid") or item.get("id") or ""), str(item.get("path") or item.get("name") or "").casefold()

    @staticmethod
    def filter_and_score(
        raw: list[dict], query: str | None, artist: str | None, album: str | None
    ) -> list[tuple[int, dict]]:
        accepted: list[tuple[int, dict]] = []
        rejected = {"type": 0, "size": 0, "video": 0, "album": 0, "artist": 0, "query": 0, "discography": 0}
        for item in raw:
            raw_type = item.get("type", {})
            item_type = str(raw_type.get("id", "") if isinstance(raw_type, dict) else raw_type)
            if item_type not in {"directory", "bundle"}:
                rejected["type"] += 1
                continue
            name = str(item.get("name") or "")
            path = str(item.get("path") or "")
            size = int(float(item.get("size", 0) or 0))
            if not name or not MIN_ALBUM_SIZE <= size <= MAX_ALBUM_SIZE:
                rejected["size"] += 1
                continue
            if looks_like_video(name):
                rejected["video"] += 1
                continue
            parent_segments = [normalize_text(seg) for seg in path_segments(path)[:-1]]
            if any(seg in _EXCLUDED_MUSIC_PATH_SEGMENTS for seg in parent_segments):
                rejected["discography"] += 1
                continue
            score = 100
            if album:
                if looks_like_discography(name):
                    rejected["discography"] += 1
                    continue
                # En álbumes homónimos ("Metallica" / "Metallica"), evitar aceptar la carpeta
                # raíz de discografía del artista (/Musica/Metallica/ o /Discografias/Metallica/).
                if artist and loose_words(name) == loose_words(artist):
                    subdirs = int(raw_type.get("directories", 0) or 0) if isinstance(raw_type, dict) else 0
                    _, artist_in_parent = artist_matches(artist, "", path)
                    if subdirs >= 3 or not artist_in_parent:
                        rejected["discography"] += 1
                        continue
                position = album_match_position(album, name, artist)
                if position is None:
                    rejected["album"] += 1
                    continue
                score -= position * 3
            if artist:
                in_name, in_path = artist_matches(artist, name, path)
                if not (in_name or in_path):
                    rejected["artist"] += 1
                    continue
                score += 20 if in_name else 10
            if not artist and not album and query and not query_matches(query, name, path):
                rejected["query"] += 1
                continue
            hits = int(item.get("hits", 0) or 0)
            score += min(hits, 10)
            accepted.append((score, item))
        nonzero_rejected = {reason: count for reason, count in rejected.items() if count}
        logger.debug(
            "Filtro de musica: raw=%d aceptados=%d descartados=%s", len(raw), len(accepted), nonzero_rejected
        )
        return accepted

    async def _build_results(self, items: list[dict], query: str | None, artist: str | None) -> list[SearchResult]:
        navigable: list[tuple[dict, str, str, str]] = []
        for item in items:
            users = item.get("users")
            user = users.get("user", {}) if isinstance(users, dict) else {}
            cid = str(user.get("cid") or "")
            hub_url = str(user.get("hub_url") or "")
            path = str(item.get("path") or "")
            if cid and hub_url and path:
                navigable.append((item, cid, hub_url, path))

        to_inspect: list[dict] = []
        seen_cids: set[str] = set()
        for item, cid, _, _ in navigable:
            if codec_in_name(str(item.get("name") or "")) or cid in seen_cids:
                continue
            seen_cids.add(cid)
            to_inspect.append(item)
            if len(to_inspect) >= self.settings.music_inspect_max:
                break

        inspected: dict[int, tuple[str | None, int, int] | None] = {}
        if to_inspect:
            open_cids = await self.airdcpp.open_filelist_ids()
            semaphore = asyncio.Semaphore(self.settings.season_inspect_concurrency)

            async def inspect(item: dict) -> tuple[str | None, int, int] | None:
                async with semaphore:
                    listing = await self.airdcpp.folder_items(item, open_cids)
                if listing is None:
                    return None
                return codec_from_files(
                    [
                        str(value.get("name") or "")
                        for value in listing
                        if str((value.get("type") or {}).get("id", "")) == "file"
                    ]
                )

            infos = await asyncio.gather(*(inspect(item) for item in to_inspect))
            for item, info in zip(to_inspect, infos, strict=True):
                inspected[id(item)] = info

        results: list[SearchResult] = []
        for item, cid, hub_url, path in navigable:
            info = inspected.get(id(item))
            codec = None
            if info is not None:
                codec, tracks, videos = info
                if videos > tracks:
                    logger.debug("Musica: descartada %r (contiene video)", item.get("name"))
                    continue
            name = str(item.get("name") or "")
            shown_artist = artist
            if not shown_artist:
                # Sin artista pedido (búsqueda libre), la carpeta superior suele serlo
                # cuando el nombre del álbum no lo incluye ("Artista/Álbum"), salvo
                # carpetas contenedoras genéricas ("Musica", "FLAC", "Downloads"...).
                parents = path_segments(path)[:-1]
                if parents and " - " not in name and normalize_text(parents[-1]) not in _GENERIC_PARENT_DIRS:
                    shown_artist = parents[-1]
            size = int(float(item.get("size", 0) or 0))
            identity = f"music:{cid}:{normalize_text(path or name)}:{size}"
            hits = int(item.get("hits", 0) or 0)
            results.append(
                SearchResult(
                    release_id=hashlib.sha1(identity.encode()).hexdigest(),
                    name=display_name(name, shown_artist, codec),
                    size=size,
                    tth=item.get("tth") or None,
                    item_type="directory",
                    source_id=item.get("id"),
                    query=query or "",
                    published_at=max(0, int(float(item.get("time", 0) or 0))),
                    availability=max(1, hits),
                    source_name=name,
                    source_path=path,
                    source_cid=cid,
                    source_hub_url=hub_url,
                    # La carpeta exacta del usuario de origen: no se vuelve a buscar
                    # por nombre al descargar (un álbum tiene muchas coincidencias).
                    download_via_filelist=True,
                )
            )
        return results
