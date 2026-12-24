import email.utils
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET

from app.models import RssFeedItem, SearchResult
from app.utils.text import detect_languages

TORZNAB_NS = "http://torznab.com/schemas/2015/feed"
NEWZNAB_NS = "http://www.newznab.com/DTD/2010/feeds/attributes/"
COMPAT_TRACKER = "udp://tracker.opentrackr.org:1337/announce"
_AUDIO_LOSSLESS_RE = re.compile(r"\b(?:flac|alac|wav|ape|dsd|lossless)\b", re.I)
_AUDIO_LOSSY_RE = re.compile(r"\b(?:mp3|aac|ogg|opus|m4a|wma)\b", re.I)
ET.register_namespace("torznab", TORZNAB_NS)
ET.register_namespace("newznab", NEWZNAB_NS)


def caps_xml(music_enabled: bool = False) -> str:
    root = ET.Element("caps")
    ET.SubElement(root, "server", version="2.0", title="AirDC++ Bridge")
    ET.SubElement(root, "limits", max="1000", default="100")
    ET.SubElement(root, "registration", available="no", open="no")
    searching = ET.SubElement(root, "searching")
    ET.SubElement(searching, "search", available="yes", supportedParams="q")
    ET.SubElement(searching, "tv-search", available="yes", supportedParams="q,season,ep,imdbid,tvdbid,tmdbid")
    ET.SubElement(searching, "movie-search", available="yes", supportedParams="q,imdbid,tmdbid")
    music = "yes" if music_enabled else "no"
    music_params = "q,artist,album" if music_enabled else "q"
    # Lidarr lee "music-search"; algunos clientes Newznab antiguos, "audio-search".
    ET.SubElement(searching, "music-search", available=music, supportedParams=music_params)
    ET.SubElement(searching, "audio-search", available=music, supportedParams=music_params)
    categories = ET.SubElement(root, "categories")
    movies = ET.SubElement(categories, "category", id="2000", name="Movies")
    ET.SubElement(movies, "subcat", id="2040", name="Movies/HD")
    ET.SubElement(movies, "subcat", id="2045", name="Movies/UHD")
    tv = ET.SubElement(categories, "category", id="5000", name="TV")
    ET.SubElement(tv, "subcat", id="5040", name="TV/HD")
    ET.SubElement(tv, "subcat", id="5045", name="TV/UHD")
    if music_enabled:
        audio = ET.SubElement(categories, "category", id="3000", name="Audio")
        ET.SubElement(audio, "subcat", id="3010", name="Audio/MP3")
        ET.SubElement(audio, "subcat", id="3040", name="Audio/Lossless")
    return _serialize(root)


def result_category(category: str | None, season: int | None = None) -> str:
    """Categoría Torznab principal de los resultados según la petición."""
    if season is not None:
        return "5000"
    first = (category or "").split(",", maxsplit=1)[0].strip()
    if first.startswith("3"):
        return "3000"
    if first.startswith("5"):
        return "5000"
    return "2000"


def _append_item(
    channel: ET.Element,
    result: SearchResult,
    base_url: str,
    api_key: str,
    category: str,
    season: int | None,
    episode: int | None,
    imdb_id: str | None = None,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    browse_enabled: bool = False,
) -> None:
    languages = list(dict.fromkeys(result.languages + detect_languages(result.name)))
    item = ET.SubElement(channel, "item")
    ET.SubElement(item, "title").text = result.name
    guid = ET.SubElement(item, "guid", isPermaLink="false")
    guid.text = result.release_id
    encoded_name = urllib.parse.quote(result.name, safe="")
    tracker = urllib.parse.quote(COMPAT_TRACKER, safe="")
    magnet = f"magnet:?xt=urn:btih:{result.release_id}&dn={encoded_name}&tr={tracker}"
    download = f"{base_url}/download/{result.release_id}.torrent?name={encoded_name}"
    if api_key:
        download += "&apikey=" + urllib.parse.quote(api_key, safe="")
    ET.SubElement(item, "link").text = magnet
    comments = f"{base_url}/browse/{result.release_id}" if browse_enabled else base_url
    if browse_enabled and api_key:
        comments += "?apikey=" + urllib.parse.quote(api_key, safe="")
    ET.SubElement(item, "comments").text = comments
    published_at = result.published_at or int(time.time())
    ET.SubElement(item, "pubDate").text = email.utils.formatdate(published_at, usegmt=True)
    ET.SubElement(item, "size").text = str(result.size)
    ET.SubElement(item, "enclosure", url=download, length=str(result.size), type="application/x-bittorrent")
    attrs = {
        "size": str(result.size),
        "infohash": result.release_id,
        "magneturl": magnet,
        "seeders": str(result.availability),
        "peers": str(result.availability),
        "downloadvolumefactor": "0",
        "uploadvolumefactor": "1",
    }
    base_cat = result_category(category, season)
    cat_values = [base_cat]
    low_name = result.name.lower()
    is_uhd = "2160p" in low_name or ("4k" in low_name and "1080p" not in low_name)
    is_hd = not is_uhd and ("1080p" in low_name or "720p" in low_name)
    if result.item_type == "validation":
        if base_cat == "2000":
            cat_values.extend(("2040", "2045"))
        elif base_cat == "5000":
            cat_values.extend(("5040", "5045"))
        elif base_cat == "3000":
            cat_values.extend(("3010", "3040"))
    elif base_cat == "2000":
        if is_uhd:
            cat_values.append("2045")
        elif is_hd:
            cat_values.append("2040")
    elif base_cat == "5000":
        if is_uhd:
            cat_values.append("5045")
        elif is_hd:
            cat_values.append("5040")
    elif base_cat == "3000":
        if _AUDIO_LOSSLESS_RE.search(result.name):
            cat_values.append("3040")
        elif _AUDIO_LOSSY_RE.search(result.name):
            cat_values.append("3010")
    for cat_val in cat_values:
        ET.SubElement(item, f"{{{TORZNAB_NS}}}attr", name="category", value=cat_val)
    if season is not None:
        attrs["season"] = str(season)
    if episode is not None:
        attrs["episode"] = str(episode)
    if imdb_id:
        attrs["imdb"] = imdb_id.removeprefix("tt")
    if tmdb_id:
        attrs["tmdbid"] = tmdb_id
    if tvdb_id:
        attrs["tvdbid"] = tvdb_id
    for name, value in attrs.items():
        ET.SubElement(item, f"{{{TORZNAB_NS}}}attr", name=name, value=value)
    for language in languages:
        ET.SubElement(item, f"{{{TORZNAB_NS}}}attr", name="language", value=language)


def feed_xml(
    results: list[SearchResult],
    base_url: str,
    api_key: str,
    category: str,
    season: int | None,
    episode: int | None,
    imdb_id: str | None = None,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    browse_enabled: bool = False,
) -> str:
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "AirDC++ Bridge"
    ET.SubElement(channel, "description").text = "Resultados de AirDC++"
    ET.SubElement(channel, "link").text = base_url
    for result in results:
        _append_item(
            channel,
            result,
            base_url,
            api_key,
            category,
            season,
            episode,
            imdb_id,
            tmdb_id,
            tvdb_id,
            browse_enabled,
        )
    return _serialize(rss)


def rss_feed_xml(
    items: list[RssFeedItem],
    base_url: str,
    api_key: str,
    *,
    offset: int = 0,
    total: int = 0,
    browse_enabled: bool = False,
) -> str:
    """Serializa el feed RSS Virtual con metadatos individuales por elemento y paginación Torznab."""
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "AirDC++ Bridge"
    ET.SubElement(channel, "description").text = "Resultados recientes de AirDC++ (RSS Virtual)"
    ET.SubElement(channel, "link").text = base_url
    ET.SubElement(channel, f"{{{NEWZNAB_NS}}}response", offset=str(offset), total=str(total))
    for entry in items:
        _append_item(
            channel,
            entry.result,
            base_url,
            api_key,
            entry.category,
            entry.season,
            entry.episode,
            entry.imdb_id,
            entry.tmdb_id,
            entry.tvdb_id,
            browse_enabled,
        )
    return _serialize(rss)


def error_xml(code: int, description: str) -> str:
    return _serialize(ET.Element("error", code=str(code), description=description))


def _serialize(element: ET.Element) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>' + ET.tostring(element, encoding="unicode")
