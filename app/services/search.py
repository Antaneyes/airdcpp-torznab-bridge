import logging
import re

from app.config import Settings
from app.models import SearchResult
from app.services.airdcpp import AirDCClient
from app.services.cache import AsyncTTLCache
from app.services.database import Repository
from app.services.metadata import MediaMetadata, MetadataClient
from app.utils.text import (
    clean_search_pattern,
    detect_languages,
    normalize_text,
    search_variants,
    strip_diacritics,
    title_roots,
)

VIDEO_EXTENSIONS = (".mkv", ".avi", ".mp4", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg")
MIN_VIDEO_SIZE = 50 * 1024 * 1024
MIN_MOVIE_DIRECTORY_SIZE = 300 * 1024 * 1024
_YEAR_IN_QUERY_RE = re.compile(r"(?:\s|\()(\d{4})(?:\)|$)")
_YEAR_TOKEN_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_WORD_SPAN_RE = re.compile(r"\w+")
_BLOCK_OPENERS = ("(", "[", "{")
_TITLE_BOUNDARY_RE = re.compile(
    r"^(?:"
    r"(?:19|20)\d{2}"
    r"|s\d{1,2}(?:e\d{1,3})?"
    r"|t\d{1,2}"
    r"|\d{1,2}x\d{1,3}"
    r"|temporada|season|staffel|temp|part|pt|ep|cap|capitulo|miniserie"
    r"|2160p|1080p|720p|576p|480p|m1080p|m720p|microhd|bdremux|4k|uhd|hd|sd|hdr|hdr10|dv|sdr|10bit"
    r"|web|webdl|webrip|bluray|bdrip|brrip|dvdrip|hdtv|hdrip|remux|repack|proper|remastered"
    r"|extended|unrated|imax|complete|completa|pack|full|edicion|director|directors|cut|special|especial"
    r"|amzn|nf|dsnp|atvp|hmax|a3p"
    r"|h264|h265|x264|x265|hevc|avc|aac|ac3|eac3|ddp|dd|dts|atmos|truehd|flac|opus|mp3"
    r"|spanish|espanol|castellano|cast|spa|esp|english|ingles|eng|dual|multi|vose|sub|subs"
    r"|es|en|us|uk|fr|de|it|jp|kr|lat|latino"
    r"|mkv|mp4|avi|m4v|mov|wmv|mpg|mpeg"
    r"|tmdb|imdb|tvdb"
    r")$"
)
_IGNORED_IDENTITY_WORDS = frozenset({"mkv", "mp4", "avi", "m4v", "mov", "wmv", "mpg", "mpeg"})
_EXTERNAL_ID_PREFIXES = frozenset({"tmdb", "imdb", "tvdb"})
_LANGUAGE_NAMES = {
    "en": "English",
    "es": "Spanish",
    "ja": "Japanese",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "ko": "Korean",
    "zh": "Chinese",
}
logger = logging.getLogger(__name__)


class SearchService:
    def __init__(
        self,
        airdcpp: AirDCClient,
        metadata: MetadataClient,
        repository: Repository,
        cache: AsyncTTLCache[list[SearchResult]],
        settings: Settings,
    ):
        self.airdcpp = airdcpp
        self.metadata = metadata
        self.repository = repository
        self.cache = cache
        self.settings = settings

    async def search(
        self,
        query: str | None,
        category: str | None,
        imdb_id: str | None,
        tmdb_id: str | None,
        tvdb_id: str | None,
        season: int | None,
        episode: int | None,
    ) -> list[SearchResult]:
        category_family = (category or "").split(",", maxsplit=1)[0][:1]
        media_type = "tv" if season is not None or (category or "").startswith("5") else "movie"
        metadata = await self.metadata.details(query, imdb_id, tmdb_id, tvdb_id, media_type)
        titles = metadata.titles
        if not titles:
            return []
        year_match = _YEAR_IN_QUERY_RE.search(query or "")
        year = year_match.group(1) if year_match else None
        variants = search_variants(titles, year if year and media_type == "movie" else None)
        if season is not None and episode is not None:
            variants = [f"{variant} S{season:02d}E{episode:02d}" for variant in variants] + [
                f"{variant} {season}x{episode:02d}" for variant in variants
            ]
        selected_variants = variants[: self.settings.search_max_variants]
        # Compartir caché por las variantes resueltas evita repetir la misma búsqueda
        # cuando Sonarr/Radarr reintenta con q="..." justo tras buscar por tvdbid/imdbid.
        key = "|".join(
            (
                ",".join(normalize_text(v) for v in selected_variants),
                str(year or ""),
                category_family,
                str(season if season is not None else ""),
                str(episode if episode is not None else ""),
            )
        )

        async def perform() -> list[SearchResult]:
            collected: dict[str, tuple[int, str, SearchResult]] = {}
            for position, variant in enumerate(selected_variants, start=1):
                raw = await self.airdcpp.search([variant], season if episode is None else None, VIDEO_EXTENSIONS)
                scored = self._filter_and_score(raw, titles, year, season, episode, media_type)
                duplicates = 0
                for entry in scored:
                    release_id = entry[2].release_id
                    if release_id in collected:
                        duplicates += 1
                    collected[release_id] = entry
                enough = len(collected) >= self.settings.search_min_accepted_results
                logger.info(
                    "Variante %d/%d query=%r raw=%d validos=%d duplicados=%d acumulados=%d decision=%s",
                    position,
                    len(selected_variants),
                    variant,
                    len(raw),
                    len(scored),
                    duplicates,
                    len(collected),
                    "detener" if enough else "continuar",
                )
                if enough:
                    break
            ranked_entries = sorted(collected.values(), key=lambda item: (-item[0], item[1], -item[2].size))
            filtered_results = [entry[2] for entry in ranked_entries]
            results = self._deduplicate_file_directories(filtered_results)
            self._infer_languages(results, metadata)
            logger.info(
                "Deduplicacion semantica: entrada=%d salida=%d eliminados=%d",
                len(filtered_results),
                len(results),
                len(filtered_results) - len(results),
            )
            await self.repository.save_releases(results)
            return results

        return await self.cache.get_or_create(key, perform)

    @staticmethod
    def _filter_and_rank(
        results: list[SearchResult],
        titles: list[str],
        year: str | None,
        season: int | None,
        episode: int | None,
        media_type: str = "movie",
    ) -> list[SearchResult]:
        scored = SearchService._filter_and_score(results, titles, year, season, episode, media_type)
        scored.sort(key=lambda item: (-item[0], item[1], -item[2].size))
        return [entry[2] for entry in scored]

    @staticmethod
    def _filter_and_score(
        results: list[SearchResult],
        titles: list[str],
        year: str | None,
        season: int | None,
        episode: int | None,
        media_type: str = "movie",
    ) -> list[tuple[int, str, SearchResult]]:
        full_aliases = [normalize_text(clean_search_pattern(title)) for title in titles]
        full_aliases = [_YEAR_TOKEN_RE.sub("", alias).strip() for alias in full_aliases]
        full_aliases = list(dict.fromkeys(alias for alias in full_aliases if alias))
        full_aliases_set = set(full_aliases)
        root_aliases = [normalize_text(root) for root in title_roots(titles)]
        root_aliases = [alias for alias in root_aliases if alias not in full_aliases_set]
        phrases = [(alias.split(), True) for alias in full_aliases] + [(alias.split(), False) for alias in root_aliases]
        episode_patterns = (
            (f"s{season:02d}e{episode:02d}", f"{season}x{episode:02d}")
            if season is not None and episode is not None
            else ()
        )
        accepted: list[tuple[int, str, SearchResult]] = []
        rejected = {"size": 0, "type": 0, "title": 0, "year": 0, "sequel": 0, "episode": 0}

        for result in results:
            if result.item_type not in {"file", "directory", "bundle"}:
                rejected["type"] += 1
                continue
            if result.size < MIN_VIDEO_SIZE:
                rejected["size"] += 1
                continue
            if (
                media_type == "movie"
                and result.item_type in {"directory", "bundle"}
                and result.size < MIN_MOVIE_DIRECTORY_SIZE
            ):
                rejected["size"] += 1
                continue
            ascii_lower = strip_diacritics(result.name).lower()
            spans = [(match.group(0), match.start(), match.end()) for match in _WORD_SPAN_RE.finditer(ascii_lower)]
            words = [span[0] for span in spans]
            normalized_name = " ".join(words)
            word_count = len(words)
            best_position: int | None = None
            best_any_position: int | None = None
            has_full_match = False
            has_boundary_match = False
            incompatible_number = False
            for phrase, is_full in phrases:
                phrase_len = len(phrase)
                limit = word_count - phrase_len + 1
                if limit <= 0:
                    continue
                first_word = phrase[0]
                for index in range(limit):
                    if words[index] != first_word or words[index : index + phrase_len] != phrase:
                        continue
                    if best_any_position is None or index < best_any_position:
                        best_any_position = index
                    next_index = index + phrase_len
                    if next_index < word_count:
                        following = words[next_index]
                        if following.isdigit() and following != year and 1 <= int(following) <= 20:
                            incompatible_number = True
                        between = ascii_lower[spans[next_index - 1][2] : spans[next_index][1]]
                        boundary_ok = any(opener in between for opener in _BLOCK_OPENERS) or bool(
                            _TITLE_BOUNDARY_RE.fullmatch(following)
                        )
                    else:
                        boundary_ok = True
                    if boundary_ok:
                        has_boundary_match = True
                        if best_position is None or index < best_position:
                            best_position = index
                        if is_full:
                            has_full_match = True
            if not has_boundary_match and media_type == "movie" and year and year in words and len(full_aliases) == 1:
                # Sin alias localizado (p. ej. sin TMDB_API_KEY), permitimos subtítulos
                # traducidos si la raíz del título está al principio y coincide el año.
                has_boundary_match = best_any_position is not None and best_any_position <= 2
                best_position = best_any_position
            # Los títulos deben aparecer como palabras completas, cerca del principio
            # y cerrados por un bloque (...)/[...], año, marcador de temporada o etiqueta técnica.
            if not has_boundary_match or best_position is None or best_position > 2:
                rejected["title"] += 1
                continue
            if year and year not in words:
                rejected["year"] += 1
                continue
            if incompatible_number:
                rejected["sequel"] += 1
                continue
            if episode_patterns:
                compact = "".join(words)
                if not any(pattern in compact for pattern in episode_patterns):
                    rejected["episode"] += 1
                    continue
            score = 100 - best_position * 10
            if has_full_match:
                score += 25
            if year:
                score += 10
            if result.tth:
                score += 4
            if result.item_type == "file":
                score += 2
            accepted.append((score, normalized_name, result))

        logger.info("Filtro de relevancia: raw=%d aceptados=%d descartados=%s", len(results), len(accepted), rejected)
        return accepted

    @staticmethod
    def _deduplicate_file_directories(results: list[SearchResult]) -> list[SearchResult]:
        def identity_words(name: str) -> list[str]:
            words = normalize_text(name).split()
            cleaned: list[str] = []
            skip_identifier = False
            for word in words:
                if word in _EXTERNAL_ID_PREFIXES:
                    skip_identifier = True
                    continue
                if skip_identifier and word.isdigit():
                    skip_identifier = False
                    continue
                skip_identifier = False
                if word not in _IGNORED_IDENTITY_WORDS:
                    cleaned.append(word)
            return cleaned

        kept: list[SearchResult] = []
        # Índices separados por tipo (archivo vs directorio/bundle) para evitar
        # comparar elementos del mismo tipo y accesos repetidos a atributos.
        file_entries: list[tuple[int, int, list[str], int]] = []
        dir_entries: list[tuple[int, int, list[str], int]] = []
        for candidate in results:
            duplicate_index = None
            candidate_words = identity_words(candidate.name)
            candidate_is_file = candidate.item_type == "file"
            candidate_size = candidate.size
            candidate_len = len(candidate_words)
            opposite = dir_entries if candidate_is_file else file_entries
            for entry_pos, (kept_index, existing_size, existing_words, existing_len) in enumerate(opposite):
                larger = candidate_size if candidate_size > existing_size else existing_size
                tolerance = larger // 500
                if tolerance < 1048576:
                    tolerance = 1048576
                if abs(candidate_size - existing_size) > tolerance:
                    continue
                if candidate_len <= existing_len:
                    if existing_words[:candidate_len] == candidate_words:
                        duplicate_index = (kept_index, entry_pos)
                        break
                elif candidate_words[:existing_len] == existing_words:
                    duplicate_index = (kept_index, entry_pos)
                    break
            if duplicate_index is None:
                kept_index = len(kept)
                kept.append(candidate)
                entry = (kept_index, candidate_size, candidate_words, candidate_len)
                (file_entries if candidate_is_file else dir_entries).append(entry)
                continue
            kept_index, entry_pos = duplicate_index
            existing = kept[kept_index]
            if candidate.tth and not existing.tth:
                kept[kept_index] = candidate
                opposite.pop(entry_pos)
                (file_entries if candidate_is_file else dir_entries).append(
                    (kept_index, candidate_size, candidate_words, candidate_len)
                )
        return kept

    @staticmethod
    def _infer_languages(results: list[SearchResult], metadata: MediaMetadata) -> None:
        localized = normalize_text(metadata.localized_title or "")
        original = normalize_text(metadata.original_title or "")
        localized_is_distinct = bool(localized and original and localized != original)
        localized_words = localized.split()
        localized_len = len(localized_words)
        original_language = _LANGUAGE_NAMES.get(metadata.original_language or "")

        for result in results:
            languages = detect_languages(result.name)
            if localized_is_distinct:
                words = normalize_text(result.name).split()
                localized_match = any(
                    words[index : index + localized_len] == localized_words
                    for index in range(min(3, len(words) - localized_len + 1))
                )
                if localized_match:
                    if "Spanish" not in languages:
                        languages.append("Spanish")
                    if original_language and "multi" in words and original_language not in languages:
                        languages.append(original_language)
            if not languages and metadata.original_language == "es":
                languages.append("Spanish")
            result.languages = languages
