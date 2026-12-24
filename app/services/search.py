import logging
import re
import time
from datetime import UTC, datetime

from app.config import Settings
from app.models import SearchResult
from app.services.airdcpp import AirDCClient
from app.services.cache import AsyncTTLCache
from app.services.database import Repository
from app.services.metadata import MediaMetadata, MetadataClient
from app.utils.text import (
    SEASON_RE,
    clean_search_pattern,
    collapse_punctuation_variants,
    detect_languages,
    episode_markers,
    format_arr_release_title,
    normalize_text,
    search_variants,
    strip_diacritics,
    title_roots,
)

VIDEO_EXTENSIONS = (".mkv", ".avi", ".mp4", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".webm")
MIN_VIDEO_SIZE = 50 * 1024 * 1024
MIN_MOVIE_DIRECTORY_SIZE = 300 * 1024 * 1024
MIN_SEASON_DIRECTORY_SIZE = 200 * 1024 * 1024
_AIR_DATE_MARGIN_SECONDS = 30 * 24 * 3600
_YEAR_IN_QUERY_RE = re.compile(r"(?:\s|\()(\d{4})(?:\)|$)")
_YEAR_TOKEN_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_BRACKETED_YEAR_RE = re.compile(r"[\[(]((?:19|20)\d{2})[\])]")
_WORD_SPAN_RE = re.compile(r"[^\W_]+")
_LEADING_BRACKET_PREFIX_RE = re.compile(r"^(?:\s*\[[^\]]*\]\s*(?:[-–—.]+\s*)?)+")
_EXTERNAL_ID_TAG_RE = re.compile(r"[\[{]\s*(tmdb|tvdb|imdb)\s*[-=:]\s*(tt\d+|\d+)\s*[\]}]", re.I)
_EXTRAS_RE = re.compile(
    r"\b(?:extras?|bonus|featurettes?|making[ ._-]+of|behind[ ._-]+the[ ._-]+scenes"
    r"|deleted[ ._-]+scenes|trailer|sample)\b",
    re.I,
)
_AUDIO_RELEASE_RE = re.compile(r"\b(?:ost|bso|soundtrack|flac|mp3|alac|wav|ape|lossless|320kbps)\b", re.I)
_BLOCK_OPENERS = ("(", "[", "{")
_TITLE_BOUNDARY_RE = re.compile(
    r"^(?:"
    r"(?:19|20)\d{2}"
    r"|s\d{1,2}(?:ep?\d{1,3})*"
    r"|t\d{1,2}"
    r"|\d{1,2}x\d{1,3}(?:x\d{1,3})*"
    r"|temporada|season|staffel|temp|part|pt|ep|cap|capitulo|miniserie"
    r"|2160p|1080p|1080i|720p|576p|480p|m2160p|m1080p|m720p|microhd|bdremux|uhdremux|uhdrip|4k|uhd|hd|sd|hdr|hdr10|dv|dovi|sdr|10bits?"
    r"|web|webdl|webrip|bluray|bdrip|brrip|dvdrip|hdtv|hdrip|remux|repack|proper|remastered|remasterizada"
    r"|extended|extendida|unrated|imax|complete|completa|pack|full|edicion|edition|version|theatrical|criterion|open|director|directors|cut|special|especial|hybrid|custom|rotulado"
    r"|amzn|nf|dsnp|atvp|hmax|a3p|bcore|bd|br"
    r"|h264|h265|x264|x265|hevc|avc|av1|aac|ac3|eac3|ddp|dd|dts|atmos|truehd|flac|opus|mp3|mlp"
    r"|spanish|espanol|castellano|cast|spa|esp|english|ingles|eng|dual|triaudio|multi|vose|sub|subs|lat|latino"
    r"|mkv|mp4|avi|m4v|mov|wmv|mpg|mpeg"
    r"|tmdb|imdb|tvdb"
    r")$"
)
_NUMBER_EQUIVALENTS = {
    "two": "2",
    "dos": "2",
    "ii": "2",
    "2": "ii",
    "three": "3",
    "tres": "3",
    "iii": "3",
    "3": "iii",
    "four": "4",
    "cuatro": "4",
    "iv": "4",
    "five": "5",
    "cinco": "5",
    "v": "5",
}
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
        *,
        max_variants: int | None = None,
        variant_offset: int = 0,
        background: bool = False,
        season_inspect_max: int | None = None,
    ) -> list[SearchResult]:
        started = time.monotonic()
        category_family = (category or "").split(",", maxsplit=1)[0][:1]
        media_type = "tv" if season is not None or (category or "").startswith("5") else "movie"
        metadata = await self.metadata.details(query, imdb_id, tmdb_id, tvdb_id, media_type)
        titles = metadata.titles
        if not titles:
            logger.info("Búsqueda sin resultados | tipo=%s sin títulos resolubles (q=%r)", media_type, query)
            return []
        year_match = _YEAR_IN_QUERY_RE.search(query or "")
        query_year = year_match.group(1) if year_match else None
        # En series (p. ej. Sonarr enviando q="Shogun 2024" o "Infamy 2026"), el año de la
        # consulta sirve para descartar remakes antiguos, no para exigir el año en cada episodio.
        year = (query_year or metadata.year) if media_type == "movie" else None
        tv_first_air_year = (metadata.year or query_year) if media_type == "tv" else None
        expected_ids = self._expected_external_ids(imdb_id, tmdb_id or metadata.tmdb_id, tvdb_id)
        variants = search_variants(titles, year if year and media_type == "movie" else None)
        if season is not None and episode is not None:
            # Intercalar SxxExx y SxEE para los 2 títulos principales antes del resto de alias,
            # evitando que episodios en formato español (7x02) queden fuera de search_max_variants.
            primary = variants[:2]
            rest = variants[2:]
            variants = (
                [f"{variant} S{season:02d}E{episode:02d}" for variant in primary]
                + [f"{variant} {season}x{episode:02d}" for variant in primary]
                + [f"{variant} S{season:02d}E{episode:02d}" for variant in rest]
                + [f"{variant} {season}x{episode:02d}" for variant in rest]
            )
        variant_limit = self.settings.search_max_variants if max_variants is None else max_variants
        if variant_offset > 0 and len(variants) > variant_limit:
            rotated = variants[variant_offset : variant_offset + variant_limit]
            if len(rotated) < variant_limit:
                for v in variants:
                    if v not in rotated:
                        rotated.append(v)
                        if len(rotated) >= variant_limit:
                            break
            selected_variants = rotated
        else:
            selected_variants = variants[:variant_limit]
        # Compartir caché por las variantes resueltas evita repetir la misma búsqueda
        # cuando Sonarr/Radarr reintenta con q="..." justo tras buscar por tvdbid/imdbid.
        key = "|".join(
            (
                ",".join(normalize_text(v) for v in selected_variants),
                str(year or tv_first_air_year or ""),
                category_family,
                str(season if season is not None else ""),
                str(episode if episode is not None else ""),
            )
        )
        folder_filter = (
            self._season_folder_filter(titles, tv_first_air_year, expected_ids, season, metadata)
            if season is not None and episode is None
            else None
        )

        executed = False
        variants_tried = 0

        async def perform() -> list[SearchResult]:
            nonlocal executed, variants_tried
            executed = True
            collected: dict[str, tuple[int, str, SearchResult]] = {}
            for position, variant in enumerate(selected_variants, start=1):
                variants_tried = position
                if background or season_inspect_max is not None:
                    raw = await self.airdcpp.search(
                        [variant],
                        season if episode is None else None,
                        VIDEO_EXTENSIONS,
                        folder_filter=folder_filter,
                        background=background,
                        season_inspect_max=season_inspect_max,
                    )
                elif folder_filter is not None:
                    raw = await self.airdcpp.search(
                        [variant],
                        season if episode is None else None,
                        VIDEO_EXTENSIONS,
                        folder_filter=folder_filter,
                    )
                else:
                    raw = await self.airdcpp.search([variant], season if episode is None else None, VIDEO_EXTENSIONS)
                scored = self._filter_and_score(
                    raw,
                    titles,
                    year,
                    season,
                    episode,
                    media_type,
                    tv_first_air_year=tv_first_air_year,
                    expected_ids=expected_ids,
                    metadata=metadata,
                )
                duplicates = 0
                for entry in scored:
                    release_id = entry[2].release_id
                    if release_id in collected:
                        duplicates += 1
                    collected[release_id] = entry
                enough = len(collected) >= self.settings.search_min_accepted_results
                logger.debug(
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
            self._normalize_arr_titles(results, metadata, media_type, year, season, episode)
            logger.debug(
                "Deduplicacion semantica: entrada=%d salida=%d eliminados=%d",
                len(filtered_results),
                len(results),
                len(filtered_results) - len(results),
            )
            await self.repository.save_releases(results)
            return results

        results = await self.cache.get_or_create(key, perform)
        elapsed = time.monotonic() - started
        label = self._format_search_label(
            media_type, metadata.canonical_title or titles[0], year or tv_first_air_year, season, episode, expected_ids
        )
        source_info = f"{variants_tried}/{len(selected_variants)} variantes" if executed else "caché"
        noun = "resultado" if len(results) == 1 else "resultados"
        logger.info("Búsqueda %s -> %d %s (%s, %.1fs)", label, len(results), noun, source_info, elapsed)
        return results

    @staticmethod
    def _format_search_label(
        media_type: str,
        title: str,
        year: str | None,
        season: int | None,
        episode: int | None,
        expected_ids: dict[str, str],
    ) -> str:
        kind = "Serie" if media_type == "tv" else "Película"
        parts = [f"{kind} {title!r}"]
        if year and media_type == "movie":
            parts.append(f"({year})")
        if season is not None and episode is not None:
            parts.append(f"S{season:02d}E{episode:02d}")
        elif season is not None:
            parts.append(f"S{season:02d}")
        if expected_ids:
            ids_str = " ".join(f"{k}={v}" for k, v in expected_ids.items())
            parts.append(f"[{ids_str}]")
        return " ".join(parts)

    @staticmethod
    def _expected_external_ids(
        imdb_id: str | None, tmdb_id: str | None, tvdb_id: str | None
    ) -> dict[str, str]:
        expected: dict[str, str] = {}
        if imdb_id and imdb_id.strip():
            raw_imdb = imdb_id.strip().lower()
            expected["imdb"] = raw_imdb if raw_imdb.startswith("tt") else f"tt{raw_imdb}"
        if tmdb_id and str(tmdb_id).strip().isdigit():
            expected["tmdb"] = str(tmdb_id).strip()
        if tvdb_id and str(tvdb_id).strip().isdigit():
            expected["tvdb"] = str(tvdb_id).strip()
        return expected

    @staticmethod
    def _check_external_ids(text: str, expected_ids: dict[str, str]) -> tuple[bool, bool]:
        """Devuelve (conflicto, coincidencia) comparando etiquetas {tmdb/tvdb/imdb-...}."""
        if not expected_ids:
            return False, False
        matched = False
        for match in _EXTERNAL_ID_TAG_RE.finditer(text):
            kind = match.group(1).lower()
            val = match.group(2).lower()
            if kind == "imdb" and val.isdigit():
                val = f"tt{val}"
            expected = expected_ids.get(kind)
            if expected:
                if val != expected:
                    return True, False
                matched = True
        return False, matched

    @staticmethod
    def _strip_leading_bracket_prefix(text: str) -> str:
        """Elimina prefijos de colección/grupo `[Ciclo ...] - ` si queda título detrás."""
        stripped = _LEADING_BRACKET_PREFIX_RE.sub("", text, count=1).strip()
        if stripped and _WORD_SPAN_RE.search(stripped):
            return stripped
        return text

    @staticmethod
    def _build_phrases(titles: list[str], year: str | None) -> tuple[list[str], list[tuple[list[str], bool]]]:
        expanded_titles: list[str] = []
        for title in titles:
            expanded_titles.append(title)
            expanded_titles.extend(collapse_punctuation_variants(title))
        raw_aliases = [normalize_text(clean_search_pattern(title)) for title in expanded_titles]
        full_aliases: list[str] = []
        for alias in raw_aliases:
            if not alias:
                continue
            cleaned = alias
            if year:
                without_year = re.sub(rf"\b{re.escape(year)}\b", "", cleaned).strip()
                cleaned = " ".join(without_year.split()) if without_year else cleaned
            if cleaned:
                full_aliases.append(cleaned)
        # Variantes equivalentes de numerales ("Parte dos" <-> "Parte 2", "Gladiator II" <-> "Gladiator 2").
        expanded_full: list[str] = []
        for alias in full_aliases:
            expanded_full.append(alias)
            tokens = alias.split()
            for idx, token in enumerate(tokens):
                alt = _NUMBER_EQUIVALENTS.get(token)
                if alt:
                    variant_tokens = list(tokens)
                    variant_tokens[idx] = alt
                    expanded_full.append(" ".join(variant_tokens))
        full_aliases = list(dict.fromkeys(expanded_full))
        full_aliases_set = set(full_aliases)
        root_aliases = [normalize_text(root) for root in title_roots(expanded_titles, year)]
        root_aliases = [alias for alias in root_aliases if alias and alias not in full_aliases_set]
        phrases = [(alias.split(), True) for alias in full_aliases] + [(alias.split(), False) for alias in root_aliases]
        return full_aliases, phrases

    @staticmethod
    def _tv_year_conflicts(name: str, tv_first_air_year: str | None, season: int | None) -> bool:
        if not tv_first_air_year or not tv_first_air_year.isdigit():
            return False
        first_year = int(tv_first_air_year)
        season_match = SEASON_RE.search(name)
        season_pos = season_match.start() if season_match else len(name)
        for y_match in _BRACKETED_YEAR_RE.finditer(name):
            found_year = int(y_match.group(1))
            if found_year < first_year - 1:
                return True
            # Si (YYYY) va antes de la temporada (o buscamos T1), es año de estreno de la serie:
            # rechaza remakes/live-action posteriores (p. ej. "One Piece (2023)" para anime de 1999).
            if (season == 1 or y_match.start() < season_pos) and found_year > first_year + 2:
                return True
        return False

    @staticmethod
    def _tv_air_timestamp(metadata: MediaMetadata | None, season: int | None, episode: int | None) -> float | None:
        if not metadata or not metadata.shares_title:
            return None
        dates = metadata.air_dates.get(season, {}) if season is not None else {}
        aired = dates.get(episode) if episode is not None else None
        aired = aired or min(dates.values(), default=None)
        if not aired and metadata.year and metadata.year.isdigit():
            aired = f"{metadata.year}-01-01"
        if not aired:
            return None
        try:
            return datetime.fromisoformat(aired).replace(tzinfo=UTC).timestamp()
        except ValueError:
            return None

    @staticmethod
    def _tv_date_conflicts(
        name: str,
        published_at: int,
        id_matched: bool,
        metadata: MediaMetadata | None,
        season: int | None,
        episode: int | None,
    ) -> bool:
        """Descarta carpetas homónimas sin año compartidas antes de la emisión de la serie nueva."""
        if id_matched or published_at <= 0 or not metadata or not metadata.shares_title:
            return False
        if _BRACKETED_YEAR_RE.search(name):
            return False
        aired_ts = SearchService._tv_air_timestamp(metadata, season, episode)
        return aired_ts is not None and published_at < aired_ts - _AIR_DATE_MARGIN_SECONDS

    @staticmethod
    def _season_folder_filter(
        titles: list[str],
        tv_first_air_year: str | None,
        expected_ids: dict[str, str],
        season: int | None = None,
        metadata: MediaMetadata | None = None,
    ):
        _, phrases = SearchService._build_phrases(titles, None)

        def matches(item: dict) -> bool:
            name = str(item.get("name") or "")
            path = str(item.get("path") or "")
            conflict, id_matched = SearchService._check_external_ids(f"{name} {path}", expected_ids)
            if conflict:
                return False
            if SearchService._tv_year_conflicts(name, tv_first_air_year, season):
                return False
            published_at = max(0, int(float(item.get("time", 0) or 0)))
            if SearchService._tv_date_conflicts(name, published_at, id_matched, metadata, season, None):
                return False
            candidate = SearchService._strip_leading_bracket_prefix(strip_diacritics(name).lower())
            spans = [(m.group(0), m.start(), m.end()) for m in _WORD_SPAN_RE.finditer(candidate)]
            words = [s[0] for s in spans]
            word_count = len(words)
            for phrase, _ in phrases:
                plen = len(phrase)
                if word_count < plen:
                    continue
                for index in range(min(2, word_count - plen + 1)):
                    if index == 1 and not (words[0].isdigit() or _YEAR_TOKEN_RE.fullmatch(words[0])):
                        continue
                    if words[index : index + plen] != phrase:
                        continue
                    if id_matched:
                        return True
                    next_index = index + plen
                    if next_index >= word_count:
                        return True
                    following = words[next_index]
                    between = candidate[spans[next_index - 1][2] : spans[next_index][1]]
                    if any(opener in between for opener in _BLOCK_OPENERS) or _TITLE_BOUNDARY_RE.fullmatch(following):
                        return True
            return False

        return matches

    @staticmethod
    def _filter_and_rank(
        results: list[SearchResult],
        titles: list[str],
        year: str | None,
        season: int | None,
        episode: int | None,
        media_type: str = "movie",
        tv_first_air_year: str | None = None,
        expected_ids: dict[str, str] | None = None,
        metadata: MediaMetadata | None = None,
    ) -> list[SearchResult]:
        scored = SearchService._filter_and_score(
            results,
            titles,
            year,
            season,
            episode,
            media_type,
            tv_first_air_year=tv_first_air_year,
            expected_ids=expected_ids,
            metadata=metadata,
        )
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
        tv_first_air_year: str | None = None,
        expected_ids: dict[str, str] | None = None,
        metadata: MediaMetadata | None = None,
    ) -> list[tuple[int, str, SearchResult]]:
        full_aliases, phrases = SearchService._build_phrases(titles, year)
        alias_vocab = frozenset(tok for alias in full_aliases for tok in alias.split())
        _sequel_words = frozenset({"ii", "iii", "iv", "v", "vi", "two", "dos", "three", "tres"})
        title_has_sequel_num = any(
            (tok.isdigit() and 2 <= int(tok) <= 20) or tok in _sequel_words
            for alias in full_aliases
            for tok in alias.split()
        )
        episode_patterns = (
            (f"s{season:02d}e{episode:02d}", f"{season}x{episode:02d}")
            if season is not None and episode is not None
            else ()
        )
        accepted: list[tuple[int, str, SearchResult]] = []
        rejected = {
            "size": 0,
            "type": 0,
            "title": 0,
            "year": 0,
            "sequel": 0,
            "episode": 0,
            "external_id": 0,
            "extras": 0,
        }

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
            if (
                media_type == "tv"
                and season is not None
                and episode is None
                and result.item_type in {"directory", "bundle"}
                and result.size < MIN_SEASON_DIRECTORY_SIZE
            ):
                rejected["size"] += 1
                continue
            if result.item_type in {"directory", "bundle"} and _AUDIO_RELEASE_RE.search(result.name):
                rejected["extras"] += 1
                continue
            if season != 0 and _EXTRAS_RE.search(result.name):
                rejected["extras"] += 1
                continue
            if expected_ids:
                id_conflict, id_matched = SearchService._check_external_ids(
                    f"{result.name} {result.source_path or ''}", expected_ids
                )
                if id_conflict:
                    rejected["external_id"] += 1
                    continue
            else:
                id_matched = False

            full_ascii_lower = strip_diacritics(result.name).lower()
            full_words = [m.group(0) for m in _WORD_SPAN_RE.finditer(full_ascii_lower)]
            ascii_lower = SearchService._strip_leading_bracket_prefix(full_ascii_lower)
            spans = [(match.group(0), match.start(), match.end()) for match in _WORD_SPAN_RE.finditer(ascii_lower)]
            words = [span[0] for span in spans]
            normalized_name = " ".join(full_words)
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
                    # Solo se permite un prefijo de 1 palabra delante del título si es un año
                    # (p. ej. "(2001) Atlantis", "2001 Amelie") o índice numérico ("1 Jungla...").
                    if index == 1 and not (words[0].isdigit() or _YEAR_TOKEN_RE.fullmatch(words[0])):
                        continue
                    if index > 1:
                        continue
                    if best_any_position is None or index < best_any_position:
                        best_any_position = index
                    next_index = index + phrase_len
                    if next_index < word_count:
                        following = words[next_index]
                        is_saga_first = (
                            media_type == "movie"
                            and bool(year)
                            and not title_has_sequel_num
                            and following in {"1", "i"}
                        )
                        if (
                            following.isdigit()
                            and following != year
                            and 1 <= int(following) <= 20
                            and not is_saga_first
                        ):
                            incompatible_number = True
                        between = ascii_lower[spans[next_index - 1][2] : spans[next_index][1]]
                        boundary_ok = (
                            is_saga_first
                            or any(opener in between for opener in _BLOCK_OPENERS)
                            or bool(_TITLE_BOUNDARY_RE.fullmatch(following))
                        )
                    else:
                        boundary_ok = True
                    if boundary_ok:
                        has_boundary_match = True
                        if best_position is None or index < best_position:
                            best_position = index
                        if is_full:
                            has_full_match = True
            if not has_boundary_match and id_matched and best_any_position is not None and best_any_position <= 1:
                # Si el lanzamiento declara explícitamente el mismo {tmdb/tvdb/imdb} pedido
                # y empieza por el título, toleramos subtítulos/ediciones ("Episodio IV" con [tmdb=11]).
                has_boundary_match = True
                best_position = best_any_position
                incompatible_number = False
            if (
                not has_boundary_match
                and media_type == "movie"
                and year
                and year in full_words
                and best_any_position is not None
                and best_any_position <= 1
            ):
                if len(full_aliases) == 1:
                    # Sin alias localizado (p. ej. sin TMDB_API_KEY), permitimos subtítulos
                    # traducidos si la raíz del título está al principio y coincide el año.
                    has_boundary_match = True
                    best_position = best_any_position
                else:
                    # Combinación de título + subtítulo presente en los alias de la misma película
                    # (p. ej. "La guerra de las galaxias. Episodio IV - Una nueva esperanza (1977)").
                    year_idx = next((i for i, w in enumerate(words) if w == year), None)
                    if year_idx is not None and year_idx > best_any_position:
                        title_span = words[best_any_position:year_idx]
                        if all(tok in alias_vocab or _TITLE_BOUNDARY_RE.fullmatch(tok) for tok in title_span):
                            has_boundary_match = True
                            best_position = best_any_position
                            incompatible_number = False
            # Los títulos deben aparecer como palabras completas al principio (tras quitar
            # prefijos [Grupo/Ciclo]) y cerrados por bloque (...)/[...], año o etiqueta técnica.
            if not has_boundary_match or best_position is None or best_position > 1:
                rejected["title"] += 1
                continue
            if year:
                year_ok = year in full_words
                if not year_ok and result.item_type == "file" and result.source_path:
                    parent = result.source_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[0].rsplit("/", 1)[-1]
                    year_ok = year in normalize_text(parent).split()
                if not year_ok:
                    rejected["year"] += 1
                    continue
            if SearchService._tv_year_conflicts(result.name, tv_first_air_year, season):
                rejected["year"] += 1
                continue
            if media_type == "tv" and SearchService._tv_date_conflicts(
                result.name, result.published_at, id_matched, metadata, season, episode
            ):
                rejected["year"] += 1
                continue
            if incompatible_number:
                rejected["sequel"] += 1
                continue
            if season is not None and episode is not None:
                markers = episode_markers(result.name)
                compact = "".join(full_words)
                ep_ok = (season, episode) in markers or any(pattern in compact for pattern in episode_patterns)
                if not ep_ok:
                    rejected["episode"] += 1
                    continue
            score = 100 - best_position * 10
            if has_full_match:
                score += 25
            if id_matched:
                score += 15
            if year:
                score += 10
            if result.tth:
                score += 4
            if result.item_type == "file":
                score += 2
            accepted.append((score, normalized_name, result))

        nonzero_rejected = {reason: count for reason, count in rejected.items() if count}
        logger.debug(
            "Filtro de relevancia: raw=%d aceptados=%d descartados=%s", len(results), len(accepted), nonzero_rejected
        )
        return accepted

    @staticmethod
    def _deduplicate_file_directories(results: list[SearchResult]) -> list[SearchResult]:
        def identity_words(name: str) -> list[str]:
            stripped = SearchService._strip_leading_bracket_prefix(name)
            words = normalize_text(stripped).split()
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

        def parent_dir(path: str | None) -> str:
            if not path:
                return ""
            norm = path.replace("\\", "/").rstrip("/")
            if "/" not in norm:
                return ""
            return norm.rsplit("/", 1)[0].casefold() + "/"

        def dir_path(path: str | None) -> str:
            if not path:
                return ""
            return path.replace("\\", "/").rstrip("/").casefold() + "/"

        kept: list[SearchResult] = []
        # Índices separados por tipo (archivo vs directorio/bundle) para evitar
        # comparar elementos del mismo tipo y accesos repetidos a atributos.
        file_entries: list[tuple[int, int, list[str], int, str, str]] = []
        dir_entries: list[tuple[int, int, list[str], int, str, str]] = []
        for candidate in results:
            duplicate_index = None
            candidate_words = identity_words(candidate.name)
            candidate_is_file = candidate.item_type == "file"
            candidate_size = candidate.size
            candidate_len = len(candidate_words)
            candidate_cid = candidate.source_cid or ""
            candidate_loc = parent_dir(candidate.source_path) if candidate_is_file else dir_path(candidate.source_path)
            opposite = dir_entries if candidate_is_file else file_entries
            for entry_pos, (
                kept_index,
                existing_size,
                existing_words,
                existing_len,
                existing_cid,
                existing_loc,
            ) in enumerate(opposite):
                larger = candidate_size if candidate_size > existing_size else existing_size
                same_parent = bool(
                    candidate_cid
                    and candidate_cid == existing_cid
                    and candidate_loc
                    and candidate_loc == existing_loc
                )
                if same_parent:
                    if abs(candidate_size - existing_size) <= max(1048576, larger // 20):
                        duplicate_index = (kept_index, entry_pos)
                        break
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
                entry = (kept_index, candidate_size, candidate_words, candidate_len, candidate_cid, candidate_loc)
                (file_entries if candidate_is_file else dir_entries).append(entry)
                continue
            kept_index, entry_pos = duplicate_index
            existing = kept[kept_index]
            if candidate.tth and not existing.tth:
                kept[kept_index] = candidate
                opposite.pop(entry_pos)
                (file_entries if candidate_is_file else dir_entries).append(
                    (kept_index, candidate_size, candidate_words, candidate_len, candidate_cid, candidate_loc)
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
                words = normalize_text(SearchService._strip_leading_bracket_prefix(result.name)).split()
                localized_match = any(
                    words[index : index + localized_len] == localized_words
                    for index in range(min(3, len(words) - localized_len + 1))
                )
                is_multi = "multi" in words or "dual" in words or "triaudio" in words
                if localized_match:
                    # No sobrescribimos un lanzamiento que declara explícitamente solo otro idioma
                    # (p. ej. "Seven (1995) [2160p AV1 EN ac3 5.0]").
                    if "Spanish" not in languages and (not languages or is_multi):
                        languages.append("Spanish")
                    if original_language and "multi" in words and original_language not in languages:
                        languages.append(original_language)
            if not languages and metadata.original_language == "es":
                languages.append("Spanish")
            result.languages = languages

    @staticmethod
    def _normalize_arr_titles(
        results: list[SearchResult],
        metadata: MediaMetadata,
        media_type: str,
        year: str | None,
        season: int | None,
        episode: int | None,
    ) -> None:
        localized = normalize_text(metadata.localized_title or "")
        original = normalize_text(metadata.original_title or "")
        localized_is_distinct = bool(localized and original and localized != original)
        localized_words = localized.split()
        localized_len = len(localized_words)

        for result in results:
            if result.source_name is None:
                result.source_name = result.name
            strip_tv_year = False
            if media_type == "tv" and season is not None and episode is None:
                # Sonarr quita (YYYY) en títulos primarios en inglés, pero falla al emparejar
                # alias españoles con año ("Cómo conocí a vuestra madre (2005)", "Aquí no hay quien viva (2003)").
                if metadata.original_language == "es":
                    strip_tv_year = True
                elif localized_is_distinct:
                    words = normalize_text(SearchService._strip_leading_bracket_prefix(result.name)).split()
                    if any(
                        words[i : i + localized_len] == localized_words
                        for i in range(min(2, len(words) - localized_len + 1))
                    ):
                        strip_tv_year = True
            result.name = format_arr_release_title(
                result.name,
                item_type=result.item_type,
                media_type=media_type,
                season=season,
                episode=episode,
                year=year,
                languages=result.languages,
                titles=metadata.titles,
                strip_tv_year=strip_tv_year,
                canonical_tv_title=metadata.canonical_title if media_type == "tv" else None,
                tv_year=metadata.year if media_type == "tv" else None,
            )
