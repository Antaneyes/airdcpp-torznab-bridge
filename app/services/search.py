import logging
import re
from datetime import UTC, datetime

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
# Margen entre la fecha del elemento compartido y la de emisión (husos, preestrenos, fechas de TVDB poco exactas).
_AIR_DATE_MARGIN = 30 * 24 * 3600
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
# Etiquetas de ID externo en nombres compartidos: {tvdb-393542}, {Tvdb=408436}, [tmdbid-603], (imdb-tt0133093)...
_EXTERNAL_ID_TAG_RE = re.compile(
    r"\s*[\{\[\(]\s*(tvdb|tmdb|imdb)(?:id)?\s*[-=:\s]\s*(tt\d+|\d+)\s*[\}\]\)]", re.IGNORECASE
)
# Etiquetas de grupo delante del título: «[HDO] ...».
_LEADING_TAGS_RE = re.compile(r"^(?:\s*[\[({][^\])}]*[\])}])+")
_LEADING_YEAR_RE = re.compile(r"^[\s._-]*[\(\[]?(?:19|20)\d{2}[\)\]]?(?=[\s._\-\[\(]|$)")
_SEASON_MARKER_RE = re.compile(r"\bS\d{1,2}(?:E\d{1,3})?\b|\b\d{1,2}x\d{2,3}\b", re.IGNORECASE)
_SPANISH_SEASON_RE = re.compile(r"\b(?:T|Temp\.?|Temporada)\s*(\d{1,2})\b", re.IGNORECASE)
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
        if media_type == "movie" and metadata.year and not year:
            # «2012» a secas devuelve todo lo de ese año: se busca antes con el de estreno («2012 2009»).
            only_years = [v for v in variants if _is_year(v.split())]
            variants = [f"{v} {metadata.year}" for v in only_years] + variants
        selected_variants = variants[: self.settings.search_max_variants]
        phrases = _title_phrases(titles)
        expected = _expected_ids(imdb_id, tmdb_id, tvdb_id)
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

        def is_plausible(result: SearchResult) -> bool:
            return not _identity_conflict(result, phrases, titles, media_type, metadata, expected, season, episode)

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
                # Lo que luego se va a descartar no cuenta: si «David Attenborough» solo da otros documentales,
                # hay que seguir y buscar el título completo.
                plausible = sum(is_plausible(entry[2]) for entry in collected.values())
                enough = plausible >= self.settings.search_min_accepted_results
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

        results = await self.cache.get_or_create(key, perform)
        # Tras la caché (compartida entre búsquedas por ID y por texto): lo que depende del ID pedido.
        identified = self._apply_identity(
            results, titles, media_type, metadata, imdb_id, tmdb_id, tvdb_id, season, episode
        )
        original_ids = {id(result) for result in results}
        renamed = [result for result in identified if id(result) not in original_ids]
        if renamed:
            # El nombre guardado es el que se usa al descargar (cliente qBittorrent y carpeta de AirDC++):
            # que sea el mismo título limpio que vio Sonarr.
            await self.repository.save_releases(renamed)
        return identified

    @staticmethod
    def _apply_identity(
        results: list[SearchResult],
        titles: list[str],
        media_type: str,
        metadata: MediaMetadata,
        imdb_id: str | None,
        tmdb_id: str | None,
        tvdb_id: str | None,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[SearchResult]:
        """Ajusta los resultados al ID que pidió el ARR, que el feed copia en cada resultado.

        - Descarta los que no son lo pedido (ver ``_identity_conflict``).
        - Series pedidas por ID: cambia el título localizado por el canónico, sin etiquetas de ID, para que Sonarr
          las reconozca por el nombre y no solo por el ID (si no, una captura automática acaba en «importBlocked»).
        """
        expected = _expected_ids(imdb_id, tmdb_id, tvdb_id)
        if not expected:
            return results
        phrases = _title_phrases(titles)
        kept: list[SearchResult] = []
        rejected = {"id": 0, "year": 0, "title": 0, "date": 0}
        renamed = 0
        for result in results:
            conflict = _identity_conflict(result, phrases, titles, media_type, metadata, expected, season, episode)
            if conflict:
                rejected[conflict] += 1
                shared = datetime.fromtimestamp(result.published_at, UTC).date() if result.published_at else "sin fecha"
                logger.info("Descartado motivo=%s compartido=%s nombre=%r", conflict, shared, result.name)
                continue
            if media_type != "tv":
                kept.append(result)
                continue
            span, following, _ = _title_span(result.name, phrases)
            display = _with_display_title(result, metadata.canonical_title, metadata.year, span, following, season)
            renamed += display is not result
            kept.append(display)
        if any(rejected.values()) or renamed:
            logger.info(
                "Identidad por ID %s: entrada=%d salida=%d descartados=%s renombrados=%d",
                expected,
                len(results),
                len(kept),
                rejected,
                renamed,
            )
        return kept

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
        full_aliases = [_without_years(normalize_text(clean_search_pattern(title))) for title in titles]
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
        discarded: dict[str, list[str]] = {
            reason: [] for reason in ("size", "type", "title", "year", "sequel", "episode")
        }

        for result in results:
            if result.item_type not in {"file", "directory", "bundle"}:
                discarded["type"].append(result.name)
                continue
            if result.size < MIN_VIDEO_SIZE:
                discarded["size"].append(result.name)
                continue
            if (
                media_type == "movie"
                and result.item_type in {"directory", "bundle"}
                and result.size < MIN_MOVIE_DIRECTORY_SIZE
            ):
                discarded["size"].append(result.name)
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
            leading_tags = _LEADING_TAGS_RE.match(ascii_lower)
            title_start = len(_WORD_SPAN_RE.findall(leading_tags.group(0))) if leading_tags else 0
            for phrase, is_full in phrases:
                phrase_len = len(phrase)
                only_year = _is_year(phrase)
                limit = word_count - phrase_len + 1
                if limit <= 0:
                    continue
                first_word = phrase[0]
                for index in range(limit):
                    if words[index] != first_word or words[index : index + phrase_len] != phrase:
                        continue
                    if only_year and index not in {0, title_start}:
                        continue  # «1917» tiene que abrir el nombre: en «El inmigrante (1917)» es el año.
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
                discarded["title"].append(result.name)
                continue
            if year and year not in words:
                discarded["year"].append(result.name)
                continue
            if incompatible_number:
                discarded["sequel"].append(result.name)
                continue
            if episode_patterns:
                compact = "".join(words)
                if not any(pattern in compact for pattern in episode_patterns):
                    discarded["episode"].append(result.name)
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

        rejected = {reason: len(names) for reason, names in discarded.items()}
        for reason, names in discarded.items():
            if names:
                # Solo una muestra: una raíz corta («Elf») da cientos de nombres que no tienen nada que ver.
                logger.info("Descartes de relevancia motivo=%s total=%d muestra=%r", reason, len(names), names[:10])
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


def _expected_ids(imdb_id: str | None, tmdb_id: str | None, tvdb_id: str | None) -> dict[str, str]:
    expected: dict[str, str] = {}
    if imdb_id and imdb_id.strip():
        value = imdb_id.strip().lower()
        expected["imdb"] = value if value.startswith("tt") else f"tt{value}"
    if tmdb_id and tmdb_id.strip().isdigit():
        expected["tmdb"] = str(int(tmdb_id.strip()))
    if tvdb_id and tvdb_id.strip().isdigit():
        expected["tvdb"] = str(int(tvdb_id.strip()))
    return expected


def _identity_conflict(
    result: SearchResult,
    phrases: list[list[str]],
    titles: list[str],
    media_type: str,
    metadata: MediaMetadata,
    expected: dict[str, str],
    season: int | None = None,
    episode: int | None = None,
) -> str | None:
    """Motivo por el que un resultado no es la película o serie pedida, o ``None`` si puede serlo.

    - ``id``: el nombre declara otro ID del mismo tipo ({tvdb-393542} si se pidió 480821).
    - ``year``: lleva un año a más de uno del de la obra pedida («A Complete Unknown (2024)» no es la de 2016).
    - ``title``: película que solo coincide en la raíz del título («Océanos con David Attenborough» al pedir «David
      Attenborough: Una vida en nuestro planeta») y ni empieza por ella ni lo confirma el año, o a la que le falta el
      número final del título («Blade Runner» al pedir «Blade Runner 2049»).
    - ``date``: serie que comparte título con otra, sin año en el nombre, y compartida antes de que se emitiera lo
      pedido (la T2 de «Scrubs» de 2001 al pedir la de 2026) o sin fecha con la que saberlo.
    """
    declared = _declared_ids(result.name, expected)
    if any(value != expected[kind] for kind, value in declared):
        return "id"
    confirmed = bool(declared)
    if not metadata.year:
        return None
    # Los años que son parte del título («Blade Runner 2049», «Space: 1999») no son el año de estreno.
    # Entre paréntesis («Ghosts (2019)») sí es el de estreno, quizá de una homónima: ``clean_search_pattern`` lo quita.
    title_years = {year for title in titles for year in _years(clean_search_pattern(title))} - {metadata.year}
    if media_type == "tv":
        name_year = _leading_year(result.name, title_years)
        if name_year:
            return "year" if abs(name_year - metadata.year) > 1 else None
        if confirmed or not metadata.shares_title:
            return None
        aired = _air_timestamp(metadata, season, episode)
        return "date" if not result.published_at or result.published_at < aired - _AIR_DATE_MARGIN else None

    span, following, phrase = _title_span(result.name, phrases)
    if span and _is_year(phrase):
        # «1917»: además del título, que abre el nombre, tiene que llevar el año de estreno o el ID.
        years = _years(result.name)
        years.remove(int(phrase[0]))
        if confirmed or any(abs(year - metadata.year) <= 1 for year in years):
            return None
        return "year" if years else "title"
    if span:
        if following and _YEAR_TOKEN_RE.fullmatch(following):
            year = int(following)
            if year in title_years:
                year = next((y for y in _years(result.name[span[1] :]) if y not in title_years), metadata.year)
            if abs(year - metadata.year) > 1:
                return "year"
        if confirmed:
            return None
        # «Blade Runner [1080p]» no es «Blade Runner 2049»: falta el número final del título o el año de estreno.
        endings = _final_years(titles, phrase, metadata.year)
        years = _years(result.name)
        if endings and not any(year in endings or abs(year - metadata.year) <= 1 for year in years):
            return "title"
        return None
    if confirmed:
        return None
    # Sin el título completo, solo la raíz: tiene que abrir el nombre y el año tiene que confirmarla.
    years = [year for year in _years(result.name) if year not in title_years]
    if years and all(abs(year - metadata.year) > 1 for year in years):
        return "year"
    words = normalize_text(_LEADING_TAGS_RE.sub("", result.name)).split()
    roots = [normalize_text(root).split() for root in title_roots(titles)]
    return None if years and any(words[: len(root)] == root for root in roots) else "title"


def _final_years(titles: list[str], phrase: list[str], released: int) -> set[int]:
    """Números con forma de año en que acaban los títulos que coinciden; vacío si alguno es así sin número."""
    endings: set[int] = set()
    for title in titles:
        alias = normalize_text(clean_search_pattern(title))
        if _without_years(alias).split() != phrase:
            continue
        last = alias.split()[-1]
        if not _YEAR_TOKEN_RE.fullmatch(last) or int(last) == released:
            return set()
        endings.add(int(last))
    return endings


def _years(text: str) -> list[int]:
    return [int(year) for year in _YEAR_TOKEN_RE.findall(strip_diacritics(text))]


def _air_timestamp(metadata: MediaMetadata, season: int | None, episode: int | None) -> float:
    """Emisión del episodio pedido; si no se sabe, la del primero de la temporada y, si no, el año de estreno."""
    dates = metadata.air_dates.get(season, {}) if season is not None else {}
    aired = dates.get(episode) if episode is not None else None
    aired = aired or min(dates.values(), default=None)
    try:
        return datetime.fromisoformat(aired or f"{metadata.year}-01-01").replace(tzinfo=UTC).timestamp()
    except ValueError:
        return datetime(metadata.year or 1970, 1, 1, tzinfo=UTC).timestamp()


def _declared_ids(name: str, expected: dict[str, str]) -> list[tuple[str, str]]:
    """IDs externos que declara el nombre, solo de los tipos que se han pedido."""
    declared: list[tuple[str, str]] = []
    for match in _EXTERNAL_ID_TAG_RE.finditer(name):
        kind = match.group(1).lower()
        if kind not in expected:
            continue
        value = match.group(2).lower()
        if kind == "imdb":
            value = value if value.startswith("tt") else f"tt{value}"
        elif value.isdigit():
            value = str(int(value))
        declared.append((kind, value))
    return declared


def _without_years(alias: str) -> str:
    """Quita los años del título para comparar, salvo que el título sea solo un año («1917»)."""
    return " ".join(_YEAR_TOKEN_RE.sub("", alias).split()) or alias


def _is_year(phrase: list[str]) -> bool:
    return len(phrase) == 1 and bool(_YEAR_TOKEN_RE.fullmatch(phrase[0]))


def _title_phrases(titles: list[str]) -> list[list[str]]:
    aliases = [_without_years(normalize_text(clean_search_pattern(title))) for title in titles]
    unique = dict.fromkeys(alias for alias in aliases if alias)
    return sorted((alias.split() for alias in unique), key=len, reverse=True)


def _title_span(
    name: str, phrases: list[list[str]]
) -> tuple[tuple[int, int] | None, str | None, list[str]]:
    """Posición (en caracteres) del título en las 3 primeras palabras del nombre, la palabra que lo sigue y el título.

    Si esa palabra es un año, la posición lo incluye (y su paréntesis o corchete de cierre).
    """
    spans = [(m.group(0), m.start(), m.end()) for m in _WORD_SPAN_RE.finditer(strip_diacritics(name).lower())]
    words = [span[0] for span in spans]
    for start in range(min(3, len(words))):
        for phrase in phrases:
            end = start + len(phrase)
            if words[start:end] != phrase:
                continue
            following = words[end] if end < len(words) else None
            stop = spans[end - 1][2]
            if following and _YEAR_TOKEN_RE.fullmatch(following):
                stop = spans[end][2]
                if stop < len(name) and name[stop] in ")]":
                    stop += 1
            return (spans[start][1], stop), following, phrase
    return None, None, []


def _with_display_title(
    result: SearchResult,
    title: str | None,
    year: int | None,
    span: tuple[int, int] | None,
    following: str | None,
    season: int | None = None,
) -> SearchResult:
    """Título que reconoce Sonarr: «Título canónico (año de estreno)» + el resto del nombre, sin etiquetas de ID.

    El nombre real queda en ``source_name`` para descargar el elemento exacto.
    """
    name = result.name
    renamed = name
    # Las posiciones vienen del nombre sin diacríticos: solo valen si la longitud no cambia.
    if title and span and len(strip_diacritics(name)) == len(name):
        head = title
        if _YEAR_TOKEN_RE.search(title):
            pass  # «Genesis (2026)»: el título de Sonarr ya lleva el año
        elif year:
            head = f"{title} ({year})"
        elif following and _YEAR_TOKEN_RE.fullmatch(following):
            head = f"{title} ({following})"
        rest = name[span[1] :]
        # Lo que va delante del título (etiqueta de grupo, carpeta repetida...) impide que Sonarr lo analice:
        # se quita, y con él los cierres de los paréntesis/corchetes que abría.
        rest = _drop_unopened_closers(rest, name[: span[0]])
        if _YEAR_TOKEN_RE.search(head):
            # El título ya lleva el año: no repetirlo si el nombre también lo traía justo detrás.
            rest = _LEADING_YEAR_RE.sub("", rest, count=1)
        renamed = head + (rest if not rest or rest[0] in " ._-[({" else " " + rest)
    renamed = " ".join(_EXTERNAL_ID_TAG_RE.sub("", renamed).split())
    if season is not None and not _SEASON_MARKER_RE.search(renamed):
        # Sonarr no entiende «T2» ni «Temporada 2»: se pone «S02» (solo si es la temporada pedida).
        renamed = _SPANISH_SEASON_RE.sub(
            lambda m: f"S{season:02d}" if int(m.group(1)) == season else m.group(0), renamed, count=1
        )
    if not renamed or renamed == name:
        return result
    return result.model_copy(update={"name": renamed, "source_name": result.source_name or name})


def _drop_unopened_closers(rest: str, prefix: str) -> str:
    pending = {")": prefix.count("(") - prefix.count(")"), "]": prefix.count("[") - prefix.count("]")}
    pending["}"] = prefix.count("{") - prefix.count("}")
    if not any(count > 0 for count in pending.values()):
        return rest
    kept: list[str] = []
    depth = {")": 0, "]": 0, "}": 0}
    openers = {"(": ")", "[": "]", "{": "}"}
    for char in rest:
        if char in openers:
            depth[openers[char]] += 1
        elif char in depth:
            if depth[char]:
                depth[char] -= 1
            elif pending[char] > 0:
                pending[char] -= 1
                continue
        kept.append(char)
    return "".join(kept)


def _leading_year(name: str, title_years: set[int]) -> int | None:
    """Primer año del nombre antes de la marca de temporada (el de estreno, por convención), sin los del título."""
    head = name
    for pattern in (_SEASON_MARKER_RE, _SPANISH_SEASON_RE):
        match = pattern.search(head)
        if match:
            head = head[: match.start()]
    return next((year for year in _years(head) if year not in title_years), None)
