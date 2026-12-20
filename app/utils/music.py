"""Utilidades de texto para búsquedas de música (Lidarr y compatibles).

En las comparticiones DC++ un álbum suele ser una carpeta y el artista aparece en
el nombre de la carpeta o en una carpeta superior::

    /Musica/Metallica/1991 - Metallica [FLAC]/
    /Music/Metallica - Master of Puppets (1986)/

Lidarr reconoce los lanzamientos por su título ("Artista - Álbum (Año) [Códec]") y
obtiene la calidad del códec y la tasa de bits del título, así que el bridge
construye un nombre sintético con esa forma cuando la carpeta no la tiene.
"""

import re

from app.utils.text import normalize_text

# Palabras que no distinguen artistas ni álbumes ("The Beatles" / "Beatles, The",
# "Simon & Garfunkel" / "Simon and Garfunkel").
_LOOSE_STOPWORDS = frozenset({"the", "and"})
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")
_NUMBER_PART_RE = re.compile(r"^[\[(]?(\d{1,4})[\])]?\.?$")
_LEADING_INDEX_RE = re.compile(r"^\d{1,3}[.)]\s+")
# Año pegado delante dentro de un bloque " - " ("1986 Metallica", "(1986) Álbum").
_HEAD_YEAR_RE = re.compile(r"^[\[(]?((?:19|20)\d{2})[\])]?[ ._]+(\S.*)$")
# En el título final solo se quita un año inequívoco: entre paréntesis/corchetes o
# pegado con punto ("1986.Álbum"). "1989 (Taylor's Version)" se queda como está.
_REST_YEAR_RE = re.compile(r"^(?:[\[(]((?:19|20)\d{2})[\])][ ._]*|((?:19|20)\d{2})\.)(\S.*)$")
_INVALID_NAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# Palabras que pueden seguir al título del álbum sin que sea otro álbum distinto.
_ALBUM_BOUNDARY_WORDS = frozenset(
    {
        "deluxe", "edition", "edicion", "remaster", "remastered", "remasterizado", "expanded", "anniversary",
        "special", "limited", "bonus", "reissue", "ep", "single", "lp", "vinyl", "vinilo", "cd", "cd1",
        "cd2", "disc", "disco", "web", "flac", "mp3", "aac", "m4a", "alac", "ogg", "opus", "wav", "ape", "wv",
        "lossless", "320", "320kbps", "256", "256kbps", "192", "v0", "v2", "vbr", "cbr", "kbps", "16bit", "24bit",
        "hi", "hires", "mqa", "sacd", "dsd", "mono", "stereo", "japan", "jp", "us", "uk", "eu", "cat", "scene",
    }
)
_VIDEO_WORDS = frozenset(
    {
        "1080p", "720p", "2160p", "480p", "x264", "x265", "h264", "h265", "hevc", "xvid", "divx", "bdrip",
        "brrip", "dvdrip", "webrip", "webdl", "hdtv", "remux", "mkv", "avi", "mp4",
    }
)
_DISCOGRAPHY_WORDS = frozenset({"discography", "discografia", "discographie", "anthology", "collection"})
_CODEC_IN_NAME_RE = re.compile(
    r"\b(?:web)?flac(?:24)?\b|\balac\b|\bmp3\b|\baac\b|\bm4a\b|\bogg\b|\bvorbis\b|\bopus\b|\bwav\b|\bape\b"
    r"|\bwavpack\b|\bwma\b",
    re.I,
)
# Extensión -> etiqueta que el parser de calidad de Lidarr reconoce. Las etiquetas
# que Lidarr solo detecta entre corchetes (APE, Opus) se añaden siempre así.
AUDIO_EXTENSIONS = {
    ".flac": "FLAC",
    ".mp3": "MP3",
    ".m4a": "M4A",
    ".aac": "AAC",
    ".ogg": "OGG",
    ".opus": "Opus",
    ".wav": "WAV",
    ".ape": "APE",
    ".wv": "WavPack",
    ".wma": "WMA",
}
VIDEO_EXTENSIONS = (".mkv", ".avi", ".mp4", ".m4v", ".mov", ".wmv", ".mpg", ".mpeg", ".vob", ".iso")


def loose_words(value: str) -> list[str]:
    return [word for word in normalize_text(value).split() if word not in _LOOSE_STOPWORDS]


def _find_phrase(words: list[str], phrase: list[str]) -> int | None:
    if not phrase:
        return None
    size = len(phrase)
    for index in range(len(words) - size + 1):
        if words[index : index + size] == phrase:
            return index
    return None


def path_segments(path: str | None) -> list[str]:
    return [segment for segment in (path or "").replace("\\", "/").split("/") if segment]


def artist_matches(artist: str, folder_name: str, path: str | None) -> tuple[bool, bool]:
    """Devuelve (en_nombre, en_ruta) según dónde aparece el artista."""
    phrase = loose_words(artist)
    if not phrase:
        return False, False
    compact = "".join(phrase)

    def contains(value: str) -> bool:
        words = loose_words(value)
        # "AC/DC" frente a "ACDC": se compara también sin separadores, pero solo
        # contra el segmento completo o su parte anterior a " - ".
        heads = {"".join(words), "".join(loose_words(value.split(" - ", 1)[0]))}
        return _find_phrase(words, phrase) is not None or compact in heads

    in_name = contains(folder_name)
    parents = path_segments(path)[:-1]
    in_path = any(contains(segment) for segment in parents)
    return in_name, in_path


_ARTIST_SEPARATOR_RE = re.compile(r"\s+[-\u2013\u2014]\s+")


def split_artist_prefix(folder_name: str, artist: str | None) -> str | None:
    """Si la carpeta empieza por "Artista - ", devuelve el resto; si no, None.

    Necesario para álbumes homónimos: en "Metallica - Load" el álbum es "Load",
    no "Metallica".
    """
    if not artist:
        return None
    parts = _ARTIST_SEPARATOR_RE.split(folder_name.strip(), maxsplit=1)
    if len(parts) != 2:
        return None
    head = loose_words(parts[0])
    phrase = loose_words(artist)
    if phrase and (head == phrase or "".join(head) == "".join(phrase)):
        return parts[1]
    return None


def album_match_position(album: str, folder_name: str, artist: str | None) -> int | None:
    """Posición del álbum en el nombre de la carpeta, o None si no es ese álbum.

    Antes del título solo se aceptan palabras del artista, un año o números
    (catálogo / orden). Después, un final, un bloque (...)/[...], un " - " o una
    etiqueta de edición o técnica. Así "Ten" no acepta "Ten Summoner's Tales".
    """
    phrase = loose_words(album)
    if not phrase:
        return None
    remainder = split_artist_prefix(folder_name, artist)
    lowered = (remainder if remainder is not None else folder_name).lower()
    spans = [(match.group(0), match.start(), match.end()) for match in re.finditer(r"\w+", lowered)]
    normalized = [normalize_text(word) for word, _, _ in spans]
    words: list[str] = []
    index_map: list[int] = []
    for original_index, word in enumerate(normalized):
        for part in word.split():
            if part not in _LOOSE_STOPWORDS:
                words.append(part)
                index_map.append(original_index)
    artist_words = set(loose_words(artist or ""))
    size = len(phrase)
    for start in range(len(words) - size + 1):
        if words[start : start + size] != phrase:
            continue
        prefix = words[:start]
        if any(not (word in artist_words or _YEAR_RE.match(word) or word.isdigit()) for word in prefix):
            continue
        end = start + size
        if end >= len(words):
            return start
        between = lowered[spans[index_map[end - 1]][2] : spans[index_map[end]][1]]
        following = words[end]
        if (
            any(opener in between for opener in "([{")
            or " - " in between
            or following in _ALBUM_BOUNDARY_WORDS
            or _YEAR_RE.match(following)
        ):
            return start
    return None


def query_matches(query: str, folder_name: str, path: str | None) -> bool:
    """Búsqueda libre (q): todas las palabras deben estar en la ruta o el nombre."""
    wanted = set(loose_words(query))
    available = set(loose_words(" ".join(path_segments(path)) + " " + folder_name))
    return bool(wanted) and wanted <= available


def looks_like_video(name: str) -> bool:
    return any(word in _VIDEO_WORDS for word in normalize_text(name).split())


def looks_like_discography(name: str) -> bool:
    return any(word in _DISCOGRAPHY_WORDS for word in normalize_text(name).split())


def codec_in_name(name: str) -> bool:
    return bool(_CODEC_IN_NAME_RE.search(name))


def codec_from_files(names: list[str]) -> tuple[str | None, int, int]:
    """Devuelve (etiqueta de códec dominante, nº de pistas de audio, nº de vídeos)."""
    counts: dict[str, int] = {}
    videos = 0
    for name in names:
        lowered = name.lower()
        if lowered.endswith(VIDEO_EXTENSIONS):
            videos += 1
            continue
        for extension, label in AUDIO_EXTENSIONS.items():
            if lowered.endswith(extension):
                counts[label] = counts.get(label, 0) + 1
                break
    if not counts:
        return None, 0, videos
    label = max(counts.items(), key=lambda item: item[1])[0]
    return label, sum(counts.values()), videos


def _is_artist(value: str, artist: str) -> bool:
    words, phrase = loose_words(value), loose_words(artist)
    return bool(phrase) and (words == phrase or "".join(words) == "".join(phrase))


def display_name(folder_name: str, artist: str | None, codec: str | None) -> str:
    """Nombre que verá Lidarr: "Artista - Álbum (Año) [Códec]".

    Con artista conocido se quitan del principio los bloques separados por " - " que
    sean números (orden, catálogo o año) o el propio artista, y se antepone el artista:
    "0242 - Deep Purple - 1972 - Machine Head" -> "Deep Purple - Machine Head (1972)".
    Si el nombre no declara el códec y se conoce por la lista de ficheros, se añade
    entre corchetes. Se quitan los caracteres que AirDC++ no admite en el nombre de
    destino para que la ruta que se informa al cliente coincida con la carpeta descargada.
    """
    name = " ".join(folder_name.split())
    if artist:
        parts = _ARTIST_SEPARATOR_RE.split(name)
        year = None
        while len(parts) > 1:
            head = _LEADING_INDEX_RE.sub("", parts[0].strip())
            head_year = _HEAD_YEAR_RE.match(head)
            if head_year:
                year = year or head_year.group(1)
                head = parts[0] = head_year.group(2)
            number = _NUMBER_PART_RE.match(head)
            if number:
                if _YEAR_RE.match(number.group(1)) and year is None:
                    year = number.group(1)
                parts.pop(0)
            elif _is_artist(head, artist):
                parts.pop(0)
            else:
                break
        rest = _LEADING_INDEX_RE.sub("", " - ".join(parts)) or " - ".join(parts)
        rest_year = _REST_YEAR_RE.match(rest)
        if rest_year:
            year = year or rest_year.group(1) or rest_year.group(2)
            rest = rest_year.group(3)
        if year and year not in normalize_text(rest).split():
            bracket = rest.find(" [")
            rest = f"{rest[:bracket]} ({year}){rest[bracket:]}" if bracket > 0 else f"{rest} ({year})"
        name = f"{artist} - {rest}"
    if codec and not codec_in_name(name):
        name = f"{name} [{codec}]"
    cleaned = " ".join(_INVALID_NAME_CHARS_RE.sub(" ", name).split()).strip(".")
    return cleaned or "download"
