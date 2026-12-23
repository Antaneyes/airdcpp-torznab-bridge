import re
import unicodedata
from functools import lru_cache

SEASON_RE = re.compile(
    r"\b(?:(?:S|T|Temporada|Season|Staffel|Temp|Part|Pt)\s*[._-]?\s*0?\d{1,2}|0?\d{1,2}\s*[ªºa]?\s*(?:Temporada|Temp))\b",
    re.I,
)
MULTI_SEASON_RE = re.compile(
    r"(?:"
    r"\b(?:s|t)\s*0?\d{1,2}\s*[-–—a]\s*(?:s|t)?\s*0?\d{1,2}\b"
    r"|\b(?:temporadas?|seasons?|temp\.?)\s*0?\d{1,2}\s*(?:[-–—]|a|al|to)\s*0?\d{1,2}\b"
    r"|\b(?:las|los|all)\s+\d{1,2}\s*(?:temporadas?|temp\.?|seasons?)\b"
    r"|\b\d{1,2}\s*(?:temporadas|seasons)\b"
    r"|\b(?:temp\.?\s*completas|temporadas\s+completas|serie\s+completa|complete\s+series|full\s+series)\b"
    r")",
    re.I,
)
_NON_WORD_RE = re.compile(r"[\W_]+")
_BRACKETS_RE = re.compile(r"\[[^]]*]|\([^)]*\)")
_CLEAN_WORDS_RE = re.compile(r"[\W_]+", flags=re.UNICODE)
_TITLE_SPLIT_RE = re.compile(r"\s*(?::|–|—)\s*|\s+-\s+")
_YEAR_FULL_RE = re.compile(r"(?:19|20)\d{2}")
_EPISODE_SE_MULTI_RE = re.compile(
    r"\bs\s*0?(\d{1,2})\s*(?:ep?|e)\s*0?(\d{1,3})(?:\s*[-–—]?\s*(?:ep?|e)\s*0?(\d{1,3})|\s*-\s*0?(\d{1,3}))?\b",
    re.I,
)
_EPISODE_X_MULTI_RE = re.compile(
    r"\b0?(\d{1,2})\s*x\s*0?(\d{1,3})(?:\s*(?:x|-)\s*(?:0?\1\s*x\s*)?0?(\d{1,3}))?\b",
    re.I,
)

_COMPACT_LANG_PAIR_RE = re.compile(r"\b(?:castellanoingles|espanolingles)\b")
_TECHNICAL_AUDIO_RE = re.compile(
    r"^(?:ddp?\d?|eac3|ac3|dts|aac|opus|truehd|flac|atmos|mp3|mlp|pcm|lpcm"
    r"|h264|h265|x264|x265|hevc|avc|av1|subs?|\d(?:\.\d)?)$"
)
_SPANISH_RE = re.compile(r"(?<![a-z])(?:spanish|espanol|castellano)\b|\b(?:spa|esp|dual)\b")
_ENGLISH_RE = re.compile(r"(?<![a-z])(?:english|ingles)\b|\beng\b")
_BRACKET_CONTENT_RE = re.compile(r"[\[({]([^\])}]+)[\])}]")
_TECH_BLOCK_RE = re.compile(
    r"\b(?:audio|subs?|ac3|eac3|ddp?|dts|aac|opus|truehd|flac|mp3|mlp|atmos"
    r"|2160p|1080p|1080i|720p|576p|480p|m1080p|m720p|4k|uhd"
    r"|x264|x265|h264|h265|hevc|avc|av1|hdr|hdr10|dv"
    r"|bluray|bdrip|brrip|bdremux|uhdrip|uhdremux|webdl|webrip|web|hdtv|\d[._ ]\d)\b"
)
_ES_WORD_RE = re.compile(r"\b(?:es|lat|latino)\b")
_EN_WORD_RE = re.compile(r"\ben\b")
_ES_LOCALE_RE = re.compile(r"\bes(?:[-_ ](?:es|la|mx|419))\b")
_EN_LOCALE_RE = re.compile(r"\ben(?:[-_ ](?:us|gb|uk|au|ca))\b")
_SUBTITLE_ARTICLES = frozenset({"the", "el", "la", "a", "an", "un", "una"})
_NON_ROOT_FIRST_WORDS = frozenset(
    {
        "a", "ante", "bajo", "con", "contra", "de", "del", "desde", "en", "entre", "hacia", "hasta", "para", "por",
        "segun", "sin", "sobre", "tras", "el", "la", "los", "las", "un", "una", "todo", "toda", "todos", "todas",
        "the", "of", "in", "on", "at", "to", "for", "from", "with", "into", "over", "under",
    }
)
_SPANISH_AFTER_A = frozenset({"el", "la", "los", "las", "un", "una", "mi", "tu", "su", "lo"})


def strip_diacritics(value: str) -> str:
    """Elimina diacríticos sin alterar el resto de la consulta enviada al hub."""
    if not value:
        return ""
    if value.isascii():
        return value
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(character for character in decomposed if not unicodedata.combining(character))


def normalize_text(value: str) -> str:
    asciiish = strip_diacritics(value)
    return " ".join(_NON_WORD_RE.sub(" ", asciiish.lower()).split())


def clean_search_pattern(value: str, max_words: int | None = None) -> str:
    value = _BRACKETS_RE.sub(" ", value or "")
    value = SEASON_RE.sub(" ", value)
    words = _CLEAN_WORDS_RE.sub(" ", value).split()
    return " ".join(words[:max_words] if max_words else words)


def title_roots(titles: list[str], year: str | None = None) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()
    for title in titles:
        root = _TITLE_SPLIT_RE.split(title, maxsplit=1)[0]
        clean = clean_search_pattern(root)
        words = clean.split()
        # Quita el año de estreno al final (p. ej. "Atlantis 2001"), pero nunca
        # borra títulos que son un año ("1917") ni números futuros del título ("Blade Runner 2049").
        if len(words) >= 2 and _YEAR_FULL_RE.fullmatch(words[-1]):
            if (year and words[-1] == year) or (year is None and 1900 <= int(words[-1]) <= 2035):
                words.pop()
        # Radarr elimina a veces los dos puntos de los subtítulos antes de
        # consultar el indexador: "Atlantis The Lost Empire 2001".
        # Evitamos cortar títulos en español con preposición ("Ataque a los Titanes", "Bajo la misma estrella").
        if len(words) >= 3:
            first_norm = normalize_text(words[0])
            second_norm = normalize_text(words[1])
            third_norm = normalize_text(words[2])
            spanish_prep_a = second_norm == "a" and (third_norm in _SPANISH_AFTER_A or len(words) < 4)
            if first_norm not in _NON_ROOT_FIRST_WORDS and second_norm in _SUBTITLE_ARTICLES and not spanish_prep_a:
                words = words[:1]
        clean = " ".join(words)
        normalized = normalize_text(clean)
        if clean and normalized not in seen:
            seen.add(normalized)
            roots.append(clean)
    return roots


def search_variants(titles: list[str], year: str | None = None) -> list[str]:
    full_titles = [clean_search_pattern(title) for title in titles]
    full_titles = list(dict.fromkeys(title for title in full_titles if title))
    roots = title_roots(titles, year)
    if year:
        base = roots + full_titles
        candidates = [title if year in normalize_text(title).split() else f"{title} {year}" for title in base]
        candidates.extend(base)
    else:
        # Sin año (series), quitamos un año de desambiguación al final ("Shogun 2024" -> "Shogun")
        # y priorizamos títulos completos frente a raíces de una sola palabra.
        tv_titles: list[str] = []
        for title in full_titles:
            words = title.split()
            if len(words) >= 2 and _YEAR_FULL_RE.fullmatch(words[-1]) and 1900 <= int(words[-1]) <= 2035:
                tv_titles.append(" ".join(words[:-1]))
            tv_titles.append(title)
        multi_roots = [r for r in roots if len(r.split()) >= 2]
        short_roots = [r for r in roots if len(r.split()) < 2]
        candidates = tv_titles + multi_roots + short_roots
    semantic_variants: list[str] = []
    seen_semantic: set[str] = set()
    for candidate in candidates:
        normalized = normalize_text(candidate)
        if candidate and normalized not in seen_semantic:
            seen_semantic.add(normalized)
            semantic_variants.append(candidate)

    # ADC compara los términos en cada cliente remoto y algunos clientes no
    # consideran equivalentes las letras acentuadas. Conservamos la consulta
    # original y añadimos una transliterada aunque ambas sean semánticamente
    # iguales para nuestros filtros locales.
    variants: list[str] = []
    seen: set[str] = set()
    for candidate in semantic_variants:
        for variant in (candidate, strip_diacritics(candidate)):
            key = " ".join(variant.casefold().split())
            if key and key not in seen:
                seen.add(key)
                variants.append(variant)
    return variants


@lru_cache(maxsize=64)
def season_pattern(season: int) -> re.Pattern[str]:
    return re.compile(
        rf"\b(?:(?:S|T|Temporada|Season|Staffel|Temp|Part|Pt)\s*[._-]?\s*0?{season}"
        rf"|0?{season}\s*[ªºa]?\s*(?:Temporada|Temp))\b",
        re.I,
    )


def is_multi_season_name(value: str) -> bool:
    """Detecta carpetas de rango o serie completa ('S01-S09', 'Temp. 1 a 3', 'Las 5 Temp.')."""
    return bool(MULTI_SEASON_RE.search(strip_diacritics(value or "")))


def episode_markers(value: str) -> list[tuple[int, int]]:
    """Devuelve todos los pares (temporada, episodio) cubiertos por un nombre de fichero.

    Soporta S01E01, S01EP01, 1x01 y episodios combinados como S01E01E02, S01E01-E02,
    S01E01-02, 10X17x18 o 1x01-02.
    """
    normalized = normalize_text(value)
    match = _EPISODE_SE_MULTI_RE.search(normalized)
    if match:
        season = int(match.group(1))
        first = int(match.group(2))
        end_raw = match.group(3) or match.group(4)
        if end_raw is not None:
            end = int(end_raw)
            if first < end <= first + 4:
                return [(season, ep) for ep in range(first, end + 1)]
        return [(season, first)]
    match = _EPISODE_X_MULTI_RE.search(normalized)
    if match:
        season = int(match.group(1))
        first = int(match.group(2))
        end_raw = match.group(3)
        if end_raw is not None:
            end = int(end_raw)
            if first < end <= first + 4:
                return [(season, ep) for ep in range(first, end + 1)]
        return [(season, first)]
    return []


def episode_marker(value: str) -> tuple[int, int] | None:
    """Devuelve temporada/episodio para los formatos habituales de scene y carpetas."""
    markers = episode_markers(value)
    return markers[0] if markers else None


def detect_languages(value: str) -> list[str]:
    """Detecta solo idiomas declarados; evita inferirlos por el nombre del grupo."""
    normalized = normalize_text(value)
    tokens = normalized.split()
    languages: list[str] = []
    compact_language_pair = bool(_COMPACT_LANG_PAIR_RE.search(normalized))

    def technical_abbreviation(abbreviation: str) -> bool:
        return any(
            token == abbreviation
            and any(_TECHNICAL_AUDIO_RE.fullmatch(candidate) for candidate in tokens[index + 1 : index + 3])
            for index, token in enumerate(tokens)
        )

    def adjacent_to_language(abbreviation: str, peers: frozenset[str]) -> bool:
        return any(
            token == abbreviation
            and (
                (index > 0 and tokens[index - 1] in peers)
                or (index + 1 < len(tokens) and tokens[index + 1] in peers)
            )
            for index, token in enumerate(tokens)
        )

    if (
        _SPANISH_RE.search(normalized)
        or compact_language_pair
        or technical_abbreviation("cast")
        or technical_abbreviation("es")
        or technical_abbreviation("lat")
        or technical_abbreviation("latino")
        or adjacent_to_language("lat", frozenset({"ing", "eng", "en", "es", "esp", "spa"}))
    ):
        languages.append("Spanish")
    if (
        _ENGLISH_RE.search(normalized)
        or compact_language_pair
        or technical_abbreviation("ing")
        or technical_abbreviation("en")
        or adjacent_to_language("ing", frozenset({"esp", "spa", "cast", "lat", "latino", "es"}))
    ):
        languages.append("English")
    for block in _BRACKET_CONTENT_RE.findall(value):
        normalized_block = normalize_text(block)
        block_tokens = normalized_block.split()
        has_es_locale = bool(_ES_LOCALE_RE.search(normalized_block))
        has_en_locale = bool(_EN_LOCALE_RE.search(normalized_block))
        technical = bool(_TECH_BLOCK_RE.search(normalized_block))
        language_list = bool(block_tokens) and all(token in {"es", "en", "lat"} for token in block_tokens)
        if has_es_locale and "Spanish" not in languages:
            languages.append("Spanish")
        if has_en_locale and "English" not in languages:
            languages.append("English")
        if not (technical or language_list):
            continue
        if _ES_WORD_RE.search(normalized_block) and "Spanish" not in languages:
            languages.append("Spanish")
        if _EN_WORD_RE.search(normalized_block) and "English" not in languages:
            languages.append("English")
    return languages
