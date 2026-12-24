import xml.etree.ElementTree as ET

from app.models import SearchResult
from app.utils.xml import caps_xml, error_xml, feed_xml


def test_caps_and_empty_feed_are_valid_xml():
    caps = caps_xml()
    assert ET.fromstring(caps).tag == "caps"
    assert 'id="2045"' in caps and 'id="5045"' in caps
    assert 'supportedParams="q,season,ep,imdbid,tvdbid,tmdbid"' in caps
    feed = ET.fromstring(feed_xml([], "http://bridge", "key", "2000", None, None))
    assert feed.findall("./channel/item") == []
    assert ET.fromstring(error_xml(900, "upstream failed")).attrib["code"] == "900"


def test_feed_contains_stable_release_contract():
    result = SearchResult(
        release_id="a" * 40,
        name="Movie & More Dual.mkv",
        size=100,
        tth="TTH",
        published_at=1_403_129_739,
        availability=4,
    )
    root = ET.fromstring(feed_xml([result], "http://bridge", "secret", "2000", None, None, "tt0230011", "10865"))
    item = root.find("./channel/item")
    assert item is not None
    assert item.findtext("title") == "Movie & More Dual.mkv"
    assert item.findtext("guid") == "a" * 40
    enclosure = item.find("enclosure")
    assert enclosure is not None
    assert enclosure.attrib["url"].endswith("apikey=secret")
    assert item.findtext("pubDate") == "Wed, 18 Jun 2014 22:15:39 GMT"
    languages = [
        attr.attrib["value"]
        for attr in item.findall("{http://torznab.com/schemas/2015/feed}attr")
        if attr.attrib["name"] == "language"
    ]
    assert languages == ["Spanish"]
    attrs = {
        attr.attrib["name"]: attr.attrib["value"] for attr in item.findall("{http://torznab.com/schemas/2015/feed}attr")
    }
    assert attrs["seeders"] == "4"
    assert "tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce" in attrs["magneturl"]
    assert attrs["imdb"] == "0230011"
    assert attrs["tmdbid"] == "10865"


def test_feed_can_link_release_title_to_browse_endpoint():
    result = SearchResult(release_id="b" * 40, name="Show S01", size=123)
    xml = feed_xml([result], "https://bridge.example", "secret key", "5000", 1, None, browse_enabled=True)
    item = ET.fromstring(xml).find("./channel/item")

    assert item is not None
    assert item.findtext("comments") == f"https://bridge.example/browse/{'b' * 40}?apikey=secret%20key"


def test_feed_emits_video_and_audio_subcategories():
    def _cats(name: str, category: str, season: int | None = None) -> list[str]:
        res = SearchResult(release_id="c" * 40, name=name, size=100)
        root = ET.fromstring(feed_xml([res], "http://bridge", "k", category, season, None))
        item = root.find("./channel/item")
        assert item is not None
        return [
            attr.attrib["value"]
            for attr in item.findall("{http://torznab.com/schemas/2015/feed}attr")
            if attr.attrib["name"] == "category"
        ]

    assert _cats("Movie (2024) 2160p WEB-DL.mkv", "2000") == ["2000", "2045"]
    assert _cats("Movie (2024) Master 4K 1080p.mkv", "2000") == ["2000", "2040"]
    assert _cats("Show S01 2160p HEVC", "5000", 1) == ["5000", "5045"]
    assert _cats("Show S01 1080p WEB-DL", "5000", 1) == ["5000", "5040"]
    assert _cats("Metallica - Master of Puppets (1986) [FLAC]", "3000") == ["3000", "3040"]
    assert _cats("Metallica - Master of Puppets (1986) [MP3]", "3000") == ["3000", "3010"]
    assert _cats("Metallica - Master of Puppets (1986)", "3000") == ["3000"]
