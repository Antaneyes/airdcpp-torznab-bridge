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
_LATIN_LETTER_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")
_SAGA_PREFIX_RE = re.compile(r"^(?:la\s+saga|the\s+\w+\s+saga)\s+", re.I)
_APOSTROPHE_RE = re.compile(r"['’`]")
_DOTTED_ACRONYM_RE = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]\.){2,}(?![A-Za-z0-9])")
_LEADING_BRACKET_PREFIX_RE = re.compile(r"^(?:\s*\[[^\]]*\]\s*(?:[-–—.]+\s*)?)+")
_LEADING_TRACK_NUM_RE = re.compile(r"^\s*\d{1,2}\s*[.)-]?\s+")
_EXTERNAL_ID_TAG_RE = re.compile(r"\s*[\[{]\s*(?:tmdb|tvdb|imdb)(?:id)?\s*[-=:]\s*(?:tt\d+|\d+)\s*[\]}]", re.I)
_ARR_SPANISH_TOKEN_RE = re.compile(r"\b(?:spanish|castellano|espa[nñ]ol)\b", re.I)
_EXPLICIT_RES_RE = re.compile(r"\b(?:2160|1080|720|576|480)[pi]\b", re.I)
_MOVIE_EDITION_BEFORE_YEAR_RE = re.compile(
    r"\s*(?:"
    r"\{edition-[^}]*\}"
    r"|[\[(]\s*(?:vers(?:i[oó]n|\.)?\s*ext(?:endida|\.)?|ed(?:ici[oó]n|\.)?\s*ext(?:endida|\.)?"
    r"|remasterizada\s+extendida[^)\]]*)\s*[\])]"
    r"|\bvers(?:i[oó]n|\.)?\s+extendida\b"
    r")\s*(?=[\[(]?(?:19|20)\d{2}[\])]?)",
    re.I,
)
_TV_PRE_SEASON_JUNK_RE = re.compile(
    r"^(?:"
    r"(?:2160|1080|720|576|480)p?(?:\s+(?:hdr(?:10)?|dv|dovi|sdr|x264|x265|hevc))*"
    r"|480[-–]57\dp"
    r"|hd\s*720p|hd\s*1080p|fhd|uhd|4k|4khdr|hdr(?:10)?|dv|dovi|hd|sd"
    r"|completa|complete|miniserie(?:\s+completa)?|serie\s+en\s+curso|pack|emi|a3p|dual|multi"
    r"|x264|x265|h\.?264|h\.?265|hevc|avc|av1"
    r"|(?:bdrip|bluray|web-?dl|webrip|microhd|mhd)(?:\s+\d{3,4}p)?"
    r"|(?:19|20)\d{2}\s*[-–]\s*(?:(?:19|20)\d{2})?"
    r")$",
    re.I,
)
_TV_PRE_SEASON_DROP_RE = re.compile(
    r"^(?:completa|complete|miniserie(?:\s+completa)?|serie\s+en\s+curso|pack|emi|hd|sd|480[-–]57\dp|(?:19|20)\d{2}\s*[-–].*)$",
    re.I,
)
_TV_PRE_SEASON_TOKEN_RE = re.compile(r"(\[[^\]]*\]|\([^)]*\)|\b(?:2160p|1080p|720p|480[-–]57\dp)\b)")
_QUALITY_NORMALIZERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bBRM(2160|1080|720)p?\b", re.I), r"BluRay mHD \1p"),
    (re.compile(r"\bBR(2160|1080|720)p?\b", re.I), r"BluRay \1p"),
    (re.compile(r"\bBDrip(2160|1080|720)p?\b", re.I), r"BDRip \1p"),
    (re.compile(r"\bWEBDL(2160|1080|720)p?\b", re.I), r"WEB-DL \1p"),
    (re.compile(r"\bWEB\s+DL\b", re.I), "WEB-DL"),
    (re.compile(r"\bm(2160|1080|720)p\b", re.I), r"mHD \1p"),
    (re.compile(r"\b(2160|1080|720)px\b", re.I), r"\1p"),
    (re.compile(r"\b(UHDRemux|UHD\s+Remux)\s+2160(?![pi\d])\b", re.I), r"\1 2160p"),
    (re.compile(r"\[(2160|1080|720)\]"), r"[\1p]"),
)
_UHDREMUX_RE = re.compile(r"\bUHDRemux\b", re.I)
_BDREMUX_RE = re.compile(r"\bBDRemux\b", re.I)
_FOURK_HDR_RE = re.compile(r"\b4KHDR\b", re.I)
_BRACKET_4K_RE = re.compile(r"\[4K\]", re.I)
_POST_MARKER_ANCHOR_RE = re.compile(
    r"(?:\b(?:S\d{1,2}(?:E[P]?\d{1,3})?|\d{1,2}x\d{1,3})\b|[\[(]?(?:19|20)\d{2}[\])]?)",
    re.I,
)
_BARE_RES_AFTER_MARKER_RE = re.compile(
    r"(?<=[\s._\-\[(])(2160|1080|720)(?=(?:$|[\s._\-\])])(?![\s._-]*(?:kbps|mbps|mb|gb|hz|khz|fps)\b))",
    re.I,
)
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
        "si", "no", "ni", "ya", "que", "quien", "como", "cuando", "donde", "mientras", "solo", "mas", "menos", "muy",
        "algo", "nada", "esto", "esta", "este", "eso", "esa", "ese", "aquel", "mi", "tu", "su", "nos", "vos",
        "the", "of", "in", "on", "at", "to", "for", "from", "with", "into", "over", "under",
        "who", "what", "when", "where", "why", "how", "if", "all", "one", "two", "new", "old", "big", "bad", "good",
        "last", "first", "my", "your", "our", "his", "her", "its", "is", "are", "was", "be", "do", "go", "get", "let",
        "make", "take", "see", "find", "call", "save", "kill", "meet", "love", "live", "die",
    }
)
_SPANISH_AFTER_A = frozenset({"el", "la", "los", "las", "un", "una", "mi", "tu", "su", "lo"})
_TV_EPISODE_SPLIT_RE = re.compile(r"\b(?:S\d{1,2}\s*E[P]?\d{1,3}|\d{1,2}x\d{1,3})\b", re.I)
_TITLE_HAS_DISAMBIGUATOR_RE = re.compile(r"\((?:(?:19|20)\d{2}|US|UK|AU|CA|ES)\)\s*$", re.I)
_MOVIE_YEAR_SPLIT_RE = re.compile(
    r"(?:"
    r"[\[{]"
    r"|\(\s*(?:2160p|1080[pi]|720p|576p|480p|4k|uhd|web[-._ ]?dl|web[-._ ]?rip|blu[-._ ]?ray"
    r"|bd[-._ ]?rip|br[-._ ]?rip|bd[-._ ]?remux|uhd[-._ ]?remux|remux|microhd|mhd|hdtv|dvdrip|dvdremux"
    r"|x264|x265|h\.?264|h\.?265|hevc|av1|dual|multi|triaudio|castellano|spanish|vose)\b"
    r"|(?<=[\s._\-])(?:2160p|1080[pi]|720p|576p|480p|m2160p|m1080p|m720p|4k|uhd"
    r"|web[-._ ]?dl|web[-._ ]?rip|blu[-._ ]?ray|bd[-._ ]?rip|br[-._ ]?rip|bd[-._ ]?remux"
    r"|uhd[-._ ]?remux|uhd[-._ ]?rip|remux|microhd|mhd|hdtv|hdrip|dvdrip|dvdremux"
    r"|x264|x265|h\.?264|h\.?265|hevc|av1|dual|multi|triaudio|castellano|spanish|vose)\b"
    r")",
    re.I,
)


def _strip_diacritics_keep_enie(value: str) -> str:
    """Elimina tildes para consultas ADC conservando ñ/Ñ (en hubs hispanos 'senor' devuelve 0)."""
    if not value or value.isascii():
        return value
    protected = value.replace("ñ", "\ue000").replace("Ñ", "\ue001")
    return strip_diacritics(protected).replace("\ue000", "ñ").replace("\ue001", "Ñ")


def diacritic_agnostic_pattern(pattern: str) -> str | None:
    """Genera una consulta ADC por subcadenas que casa con y sin tildes en 1 sola búsqueda.

    En ADC/AirDC++, cada término se busca como subcadena literal sin plegar tildes.
    Reemplazando cada palabra acentuada por su fragmento sin tilde más largo (>=4 letras,
    conservando ñ/Ñ), una sola búsqueda recupera a la vez versiones con y sin tilde.
    Devuelve ``None`` si el patrón no tiene tildes o quedaría demasiado corto/genérico.
    """
    words = pattern.split()
    out_words: list[str] = []
    changed = False
    dropped = 0
    for word in words:
        word_no_enie = word.replace("ñ", "n").replace("Ñ", "N")
        if word_no_enie == strip_diacritics(word_no_enie):
            out_words.append(word)
            continue
        changed = True
        parts: list[str] = []
        buf: list[str] = []
        for ch in word:
            if ch in "ñÑ" or ch == strip_diacritics(ch):
                buf.append(ch)
            elif buf:
                parts.append("".join(buf))
                buf = []
        if buf:
            parts.append("".join(buf))
        best = max(parts, key=len) if parts else ""
        if len(best) >= 4:
            out_words.append(best)
        else:
            dropped += 1

    if not changed:
        return None
    alpha_words = [w for w in out_words if any(c.isalpha() for c in w)]
    meaningful = [w for w in alpha_words if len(w) >= 3]
    strong = [w for w in meaningful if len(w) >= 4]
    has_year = any(_YEAR_FULL_RE.fullmatch(w) for w in out_words)
    if not strong:
        return None
    if len(meaningful) == 1:
        # Con una sola palabra útil: exigir >=5 letras y no aceptar si además se omitió
        # otra palabra del título sin año (evita consultas genéricas de 1 sola palabra).
        if len(meaningful[0]) < 5 or (dropped > 0 and not has_year):
            return None
    return " ".join(out_words)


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
        # Nunca truncamos a raíces cortas (<4 letras, p. ej. "Si la vida..." -> "Si")
        # ni frases comunes en español/inglés ("Ataque a los Titanes", "Como el perro...").
        if len(words) >= 3:
            first_norm = normalize_text(words[0])
            second_norm = normalize_text(words[1])
            third_norm = normalize_text(words[2])
            spanish_prep_a = second_norm == "a" and (third_norm in _SPANISH_AFTER_A or len(words) < 4)
            if (
                len(first_norm) >= 4
                and first_norm not in _NON_ROOT_FIRST_WORDS
                and second_norm in _SUBTITLE_ARTICLES
                and not spanish_prep_a
            ):
                words = words[:1]
        clean = " ".join(words)
        normalized = normalize_text(clean)
        if clean and normalized not in seen:
            seen.add(normalized)
            roots.append(clean)
    return roots


def has_latin_script(value: str) -> bool:
    """Indica si el texto usa escritura latina o solo dígitos/símbolos (descarta CJK/cirílico con números)."""
    return bool(_LATIN_LETTER_RE.search(value)) or (
        any(ch.isdigit() for ch in value) and not any(ch.isalpha() for ch in value)
    )


def collapse_punctuation_variants(value: str) -> list[str]:
    """Devuelve variantes colapsando apóstrofos ('Ocean's'->'Oceans') y siglas ('E.T.'->'ET')."""
    variants: list[str] = []
    no_apos = _APOSTROPHE_RE.sub("", value)
    if no_apos != value:
        variants.append(no_apos)
    collapsed_acronyms = _DOTTED_ACRONYM_RE.sub(lambda m: m.group(0).replace(".", ""), value)
    if collapsed_acronyms != value:
        variants.append(collapsed_acronyms)
    if no_apos != value and collapsed_acronyms != value:
        both = _DOTTED_ACRONYM_RE.sub(lambda m: m.group(0).replace(".", ""), no_apos)
        variants.append(both)
    saga_stripped = _SAGA_PREFIX_RE.sub("", value).strip()
    if saga_stripped and saga_stripped != value:
        variants.append(saga_stripped)
    return list(dict.fromkeys(v for v in variants if v))


def search_variants(titles: list[str], year: str | None = None) -> list[str]:
    latin_titles = [t for t in titles if has_latin_script(t)]
    effective_titles = latin_titles or titles
    expanded_titles: list[str] = []
    for title in effective_titles:
        expanded_titles.append(title)
        saga_stripped = _SAGA_PREFIX_RE.sub("", title).strip()
        if saga_stripped and saga_stripped != title:
            expanded_titles.append(saga_stripped)
    full_titles = [clean_search_pattern(title) for title in expanded_titles]
    full_titles = list(dict.fromkeys(title for title in full_titles if title))
    roots = title_roots(expanded_titles, year)
    def _dedup_semantic(raw_candidates: list[str], seen_norm: set[str]) -> list[str]:
        out: list[str] = []
        for candidate in raw_candidates:
            normalized = normalize_text(candidate)
            if candidate and normalized not in seen_norm:
                seen_norm.add(normalized)
                out.append(candidate)
        return out

    seen_semantic: set[str] = set()
    if year:
        base = roots + full_titles
        with_year = _dedup_semantic(
            [title if year in normalize_text(title).split() else f"{title} {year}" for title in base],
            seen_semantic,
        )
        without_year = _dedup_semantic(base, seen_semantic)
        blocks = [with_year, without_year]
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
        semantic_variants = _dedup_semantic(tv_titles + multi_roots + short_roots, seen_semantic)
        blocks = [semantic_variants[:2], semantic_variants[2:]]

    # ADC busca cada término como subcadena literal sin plegar tildes. Cuando un título
    # con tilde admite una subcadena segura (>=4 letras, >=5 si es palabra única), esa
    # sola búsqueda recupera a la vez resultados con y sin tilde en el primer intento;
    # el título exacto queda detrás como red de seguridad y, si no cabe subcadena
    # (p. ej. "Amélie", "Río"), se emite el par original + sin tilde (conservando ñ).
    variants: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        key = " ".join(candidate.casefold().split())
        if key and key not in seen:
            seen.add(key)
            variants.append(candidate)

    for block in blocks:
        agnostics = [diacritic_agnostic_pattern(candidate) for candidate in block]
        for candidate, agnostic in zip(block, agnostics, strict=True):
            _add(agnostic if agnostic is not None else candidate)
        for candidate, agnostic in zip(block, agnostics, strict=True):
            if agnostic is not None:
                _add(candidate)
            else:
                _add(_strip_diacritics_keep_enie(candidate))
    return variants


@lru_cache(maxsize=64)
def season_pattern(season: int) -> re.Pattern[str]:
    if season == 0:
        return re.compile(
            r"\b(?:(?:S|T|Temporada|Season|Staffel|Temp|Part|Pt)\s*[._-]?\s*0?0"
            r"|0?0\s*[ªºa]?\s*(?:Temporada|Temp)|Specials?|Especiales)\b",
            re.I,
        )
    return re.compile(
        rf"\b(?:(?:S|T|Temporada|Season|Staffel|Temp|Part|Pt)\s*[._-]?\s*0?{season}"
        rf"|0?{season}\s*[ªºa]?\s*(?:Temporada|Temp))\b",
        re.I,
    )


def _insert_movie_year(stem: str, year: str) -> str:
    """Inserta ``(YYYY)`` justo tras el título de película y antes de tags técnicos o ``[...]``."""
    match = _MOVIE_YEAR_SPLIT_RE.search(stem)
    if match:
        head = stem[: match.start()].rstrip(" ._-")
        if head and re.search(r"[^\W_]", head):
            tail = stem[match.start() :].lstrip(" ._-")
            return f"{head} ({year}) {tail}" if tail else f"{head} ({year})"
    return f"{stem} ({year})"


def format_arr_release_title(
    name: str,
    *,
    item_type: str = "file",
    media_type: str = "movie",
    season: int | None = None,
    episode: int | None = None,
    year: str | None = None,
    languages: list[str] | None = None,
    titles: list[str] | None = None,
    strip_tv_year: bool = False,
    canonical_tv_title: str | None = None,
    tv_year: str | None = None,
) -> str:
    """Normaliza un título del hub DC++ para que Radarr/Sonarr lo parseen sin fallos.

    Conserva siempre las etiquetas de grupo/edición que usan los Custom Formats
    (HDO, HDC, HDCity, GrupoHDS, HDSpain, Remux, VOSE, LAT, DV, HDR10, etc.).
    """
    ext = ""
    stem = name.strip()
    if item_type == "file" and "." in stem:
        base, dot_ext = stem.rsplit(".", 1)
        if dot_ext.lower() in {"mkv", "avi", "mp4", "m4v", "mov", "wmv", "mpg", "mpeg", "ts", "webm"}:
            stem = base
            ext = f".{dot_ext}"

    # 1. Quitar prefijos [Ciclo ...] - , [MEGAPACK], [.HDG], [Dune 2024], etc.
    stripped = _LEADING_BRACKET_PREFIX_RE.sub("", stem, count=1).strip()
    if stripped and re.search(r"[^\W_]", stripped):
        stem = stripped

    # 2. En películas, quitar índices numéricos de saga al inicio ("01. Gladiator", "11. The Batman")
    # solo si ninguno de los títulos reales empieza por dígito ("1917", "300", "2001").
    if media_type == "movie":
        title_starts_with_digit = any(re.match(r"^\s*\d", t or "") for t in (titles or ()))
        if not title_starts_with_digit:
            without_num = _LEADING_TRACK_NUM_RE.sub("", stem, count=1).strip()
            if without_num and re.match(r"^[A-Za-zÀ-ÖØ-öø-ÿ]", without_num):
                stem = without_num

    # 3. Normalizar etiquetas técnicas españolas que Radarr/Sonarr degradan a WEBDL-720p/SDTV/480p.
    for pattern, repl in _QUALITY_NORMALIZERS:
        stem = pattern.sub(repl, stem)
    if not _EXPLICIT_RES_RE.search(stem):
        anchor = _POST_MARKER_ANCHOR_RE.search(stem)
        if anchor:
            tail = _BARE_RES_AFTER_MARKER_RE.sub(r"\1p", stem[anchor.end() :], count=1)
            stem = stem[: anchor.end()] + tail
    if not _EXPLICIT_RES_RE.search(stem):
        if _UHDREMUX_RE.search(stem):
            stem = _UHDREMUX_RE.sub("UHDRemux 2160p", stem, count=1)
        elif _BDREMUX_RE.search(stem):
            stem = _BDREMUX_RE.sub("BDRemux 1080p", stem, count=1)
        elif _FOURK_HDR_RE.search(stem):
            stem = _FOURK_HDR_RE.sub("2160p HDR", stem, count=1)
        elif _BRACKET_4K_RE.search(stem):
            stem = _BRACKET_4K_RE.sub("[2160p]", stem, count=1)

    # 4. Películas: mover edición antes del año hacia después y rescatar año si faltaba.
    if media_type == "movie":
        ed_match = _MOVIE_EDITION_BEFORE_YEAR_RE.search(stem)
        if ed_match:
            ed_text = ed_match.group(0).strip()
            stem = (stem[: ed_match.start()] + " " + stem[ed_match.end() :]).strip()
            stem = f"{stem} {ed_text}"
        if year and not re.search(rf"\b{re.escape(year)}\b|[\[(](?:19|20)\d{{2}}[\])]", stem):
            stem = _insert_movie_year(stem, year)

    # 5. Series: limpiar {tmdb/tvdb} que rompen Sonarr, normalizar T1/Temporada 1 -> S01,
    # recolocar tags técnicos que queden delante de Sxx y usar el título canónico de Sonarr si existe.
    if media_type == "tv":
        stem = _EXTERNAL_ID_TAG_RE.sub("", stem).strip()
        canonical_head: str | None = None
        if canonical_tv_title:
            if _TITLE_HAS_DISAMBIGUATOR_RE.search(canonical_tv_title):
                canonical_head = canonical_tv_title
            elif tv_year:
                canonical_head = f"{canonical_tv_title} ({tv_year})"
            else:
                canonical_head = canonical_tv_title
        if season is not None and episode is None:
            canonical_s = f"S{season:02d}"
            s_re = season_pattern(season)
            if not re.search(rf"\b{canonical_s}\b", stem):
                stem = s_re.sub(canonical_s, stem, count=1)
            stem = re.sub(rf"\s*[-–—]+\s*(?={canonical_s}\b)", " ", stem)
            s_match = re.search(rf"\b{canonical_s}\b", stem)
            if s_match:
                prefix = stem[: s_match.start()].strip()
                suffix = stem[s_match.end() :].strip()
                moved_tags: list[str] = []

                def _extract_pre_tag(match: re.Match[str]) -> str:
                    raw_tok = match.group(0)
                    inner = raw_tok[1:-1].strip() if raw_tok[0] in "[(" else raw_tok.strip()
                    if _TV_PRE_SEASON_JUNK_RE.fullmatch(inner):
                        if not _TV_PRE_SEASON_DROP_RE.fullmatch(inner):
                            norm_inner = re.sub(r"^HD\s*(720p|1080p)$", r"\1", inner, flags=re.I)
                            if norm_inner.lower() not in suffix.lower():
                                moved_tags.append(norm_inner)
                        return " "
                    return raw_tok

                cleaned_prefix = _TV_PRE_SEASON_TOKEN_RE.sub(_extract_pre_tag, prefix)
                cleaned_prefix = re.sub(r"\[((?:19|20)\d{2})\]", r"(\1)", cleaned_prefix)
                if strip_tv_year:
                    cleaned_prefix = re.sub(r"\s*\((?:19|20)\d{2}\)\s*", " ", cleaned_prefix)
                cleaned_prefix = " ".join(cleaned_prefix.split()).strip(" -._")
                final_prefix = canonical_head or cleaned_prefix
                if final_prefix:
                    extra = " ".join(moved_tags)
                    parts = [final_prefix, canonical_s]
                    if suffix:
                        parts.append(suffix)
                    if extra:
                        parts.append(extra)
                    stem = " ".join(parts)
        elif canonical_head:
            ep_match = _TV_EPISODE_SPLIT_RE.search(stem)
            if ep_match:
                tail = stem[ep_match.start() :].strip()
                stem = f"{canonical_head} {tail}"

    # 6. Visibilidad explícita de idioma español para el CF 'Idioma - Español' de Radarr/Sonarr.
    if languages and "Spanish" in languages and not _ARR_SPANISH_TOKEN_RE.search(stem):
        stem = f"{stem} SPANISH"

    stem = " ".join(stem.split())
    return f"{stem}{ext}"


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
