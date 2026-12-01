import re
import unicodedata
from functools import lru_cache

SEASON_RE = re.compile(
    r"\b(?:(?:S|T|Temporada|Season|Staffel|Temp|Part|Pt)\s*[._-]?\s*0?\d{1,2}|0?\d{1,2}\s*[ªºa]?\s*(?:Temporada|Temp))\b",
    re.I,
)
_NON_WORD_RE = re.compile(r"[^\w]+")
_BRACKETS_RE = re.compile(r"\[[^]]*]|\([^)]*\)")
_CLEAN_WORDS_RE = re.compile(r"[\W_]+", flags=re.UNICODE)
_TITLE_SPLIT_RE = re.compile(r"\s*(?::|–|—)\s*|\s+-\s+")
_YEAR_FULL_RE = re.compile(r"(?:19|20)\d{2}")
_EPISODE_SE_RE = re.compile(r"\bs\s*0?(\d{1,2})\s*e\s*0?(\d{1,3})\b", re.I)
_EPISODE_X_RE = re.compile(r"\b0?(\d{1,2})\s*x\s*0?(\d{1,3})\b", re.I)

_COMPACT_LANG_PAIR_RE = re.compile(r"\b(?:castellanoingles|espanolingles)\b")
_TECHNICAL_AUDIO_RE = re.compile(r"^(?:ddp?|eac3|ac3|dts|aac|opus|truehd|flac|atmos|mp3|\d(?:\.\d)?)$")
_SPANISH_RE = re.compile(r"\b(?:spanish|espanol|castellano|spa|esp|dual)\b")
_ENGLISH_RE = re.compile(r"\b(?:english|ingles|eng)\b")
_BRACKET_CONTENT_RE = re.compile(r"[\[({]([^\])}]+)[\])}]")
_TECH_BLOCK_RE = re.compile(r"\b(?:audio|subs?|ac3|eac3|dts|aac|opus|truehd|flac|mp3|\d[._ ]\d)\b")
_ES_WORD_RE = re.compile(r"\bes\b")
_EN_WORD_RE = re.compile(r"\ben\b")
_SUBTITLE_ARTICLES = frozenset({"the", "el", "la", "a", "an", "un", "una"})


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


def title_roots(titles: list[str]) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()
    for title in titles:
        root = _TITLE_SPLIT_RE.split(title, maxsplit=1)[0]
        clean = clean_search_pattern(root)
        words = clean.split()
        if words and _YEAR_FULL_RE.fullmatch(words[-1]):
            words.pop()
        # Radarr elimina a veces los dos puntos de los subtítulos antes de
        # consultar el indexador: "Atlantis The Lost Empire 2001".
        if len(words) >= 3 and normalize_text(words[1]) in _SUBTITLE_ARTICLES:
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
    roots = title_roots(titles)
    with_year = roots + full_titles
    candidates = (
        [title if year in normalize_text(title).split() else f"{title} {year}" for title in with_year]
        if year
        else with_year
    )
    candidates.extend(roots + full_titles)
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


def episode_marker(value: str) -> tuple[int, int] | None:
    """Devuelve temporada/episodio para los formatos habituales de scene y carpetas."""
    normalized = normalize_text(value)
    match = _EPISODE_SE_RE.search(normalized) or _EPISODE_X_RE.search(normalized)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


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

    if _SPANISH_RE.search(normalized) or compact_language_pair or technical_abbreviation("cast"):
        languages.append("Spanish")
    if _ENGLISH_RE.search(normalized) or compact_language_pair or technical_abbreviation("ing"):
        languages.append("English")
    for block in _BRACKET_CONTENT_RE.findall(value):
        normalized_block = normalize_text(block)
        block_tokens = normalized_block.split()
        technical = bool(_TECH_BLOCK_RE.search(normalized_block))
        language_list = bool(block_tokens) and all(token in {"es", "en"} for token in block_tokens)
        if not (technical or language_list):
            continue
        if _ES_WORD_RE.search(normalized_block) and "Spanish" not in languages:
            languages.append("Spanish")
        if _EN_WORD_RE.search(normalized_block) and "English" not in languages:
            languages.append("English")
    return languages
