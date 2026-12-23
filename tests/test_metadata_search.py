from datetime import UTC, datetime
from typing import Any, cast

import httpx

from app.config import Settings
from app.models import SearchResult
from app.services.cache import AsyncTTLCache
from app.services.metadata import MediaMetadata, MetadataClient
from app.services.search import SearchService


async def test_tmdb_metadata_is_optional_and_deduplicated():
    def handler(request: httpx.Request):
        assert request.url.path == "/3/movie/10"
        return httpx.Response(
            200,
            json={
                "title": "Título",
                "original_title": "Title",
                "original_language": "en",
                "alternative_titles": {"titles": [{"iso_3166_1": "ES", "title": "Título"}]},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MetadataClient(http, "key")
    assert await client.titles("Original query", tmdb_id="10", media_type="movie") == [
        "Título",
        "Title",
        "Original query",
    ]
    assert await client.titles("Original query", tmdb_id="10", media_type="movie") == [
        "Título",
        "Title",
        "Original query",
    ]
    await http.aclose()


async def test_tvmaze_aliases_and_metadata_failures():
    def handler(request: httpx.Request):
        if request.url.path == "/lookup/shows":
            return httpx.Response(200, json={"id": 2, "name": "Show"})
        if request.url.path == "/shows/2/akas":
            return httpx.Response(
                200,
                json=[
                    {"name": "Serie", "country": {"code": "ES"}},
                    {"name": "Ignored", "country": {"code": "US"}},
                ],
            )
        return httpx.Response(500)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MetadataClient(http)
    assert await client.titles("Query", tvdb_id="22", media_type="tv") == ["Show", "Serie", "Query"]
    assert await MetadataClient(http, "key")._tmdb_titles(None, "missing", "movie") == []
    await http.aclose()


async def test_search_service_persists_results_and_uses_cache():
    class Metadata:
        async def details(self, *args):
            return MediaMetadata(["Movie"])

    class AirDC:
        calls = 0

        async def search(self, variants, season, extensions):
            self.calls += 1
            return [
                SearchResult(
                    release_id="a" * 40,
                    name="Movie.2024.mkv",
                    size=100 * 1024 * 1024,
                    tth="TTH",
                )
            ]

    class Repository:
        def __init__(self):
            self.releases = []
            self.hashes = []

        async def save_releases(self, results):
            for result in results:
                self.releases.append(result)
                if result.tth:
                    self.hashes.append((result.tth, result.release_id))

    air = AirDC()
    repository = Repository()
    service = SearchService(
        cast(Any, air),
        cast(Any, Metadata()),
        cast(Any, repository),
        AsyncTTLCache(60, 1, 10),
        Settings(testing=True),
    )
    first = await service.search("Movie 2024", "2000", None, None, None, None, None)
    second = await service.search("Movie 2024", "2000,2040", "tt1", "10", None, None, None)
    assert first == second
    assert air.calls == 2
    assert repository.hashes == [("TTH", "a" * 40)]

    # Búsqueda por tvdb_id seguida de fallback por query comparte caché si resuelven a la misma variante.
    by_id = await service.search(None, "5000", None, None, "266775", 6, None)
    by_query = await service.search("Movie", "5000", None, None, None, 6, None)
    assert by_id == by_query
    assert air.calls == 3


async def test_single_episode_search_falls_back_to_1x01_format():
    mib = 1024 * 1024

    class Metadata:
        async def details(self, *args):
            return MediaMetadata(["La Ruta"], "La Ruta", "La Ruta", "es")

    class AirDC:
        def __init__(self):
            self.queries: list[str] = []

        async def search(self, variants, season, extensions):
            self.queries.append(variants[0])
            if variants[0].endswith("1x01"):
                return [
                    SearchResult(
                        release_id="e" * 40,
                        name="La Ruta 1x01 1080p.mkv",
                        size=800 * mib,
                        tth="TTHEP1",
                    )
                ]
            return []

    class Repository:
        async def save_releases(self, results):
            pass

    air = AirDC()
    service = SearchService(
        cast(Any, air),
        cast(Any, Metadata()),
        cast(Any, Repository()),
        AsyncTTLCache(60, 1, 10),
        Settings(testing=True),
    )
    results = await service.search("La Ruta", "5000", None, None, None, 1, 1)
    assert air.queries == ["La Ruta S01E01", "La Ruta 1x01"]
    assert [r.release_id for r in results] == ["e" * 40]


def test_relevance_filter_rejects_substrings_wrong_year_and_small_files():
    mib = 1024 * 1024
    results = [
        SearchResult(release_id="1", name="Her.2013.1080p.Dual.mkv", size=900 * mib, tth="A"),
        SearchResult(release_id="2", name="Together.2013.mkv", size=900 * mib, tth="B"),
        SearchResult(release_id="3", name="Her.2025.mkv", size=900 * mib, tth="C"),
        SearchResult(release_id="4", name="Her.2013.sample.mkv", size=20 * mib, tth="D"),
        SearchResult(release_id="5", name="Her 3 The Return 2013.mkv", size=900 * mib, tth="E"),
    ]
    filtered = SearchService._filter_and_rank(results, ["Her"], "2013", None, None)
    assert [result.release_id for result in filtered] == ["1"]


def test_relevance_filter_rejects_longer_unrelated_titles():
    gib = 1024**3
    results = [
        SearchResult(
            release_id="ok1", name="La Ruta (2022) S01 1080p WEB-DL SPANISH", size=10 * gib, item_type="bundle"
        ),
        SearchResult(release_id="ok2", name="La Ruta [2022] [4K] S01", size=23 * gib, item_type="bundle"),
        SearchResult(release_id="ok3", name="la ruta S01", size=7 * gib, item_type="bundle"),
        SearchResult(
            release_id="ok4", name="La Ruta (2022) T1 [A3P 1080p WEBDL]", size=18 * gib, item_type="directory"
        ),
        SearchResult(release_id="bad1", name="La ruta del dinero S01 1080p DTS 5 1", size=43 * gib, item_type="bundle"),
        SearchResult(release_id="bad2", name="La Ruta del Sol S01 1080p", size=12 * gib, item_type="bundle"),
    ]
    filtered = SearchService._filter_and_rank(results, ["La Ruta"], None, 1, None, "tv")
    assert {result.release_id for result in filtered} == {"ok1", "ok2", "ok3", "ok4"}


def test_relevance_filter_accepts_bracket_blocks_editions_and_movie_subtitles():
    gib = 1024**3
    tv_results = [
        SearchResult(release_id="mhd", name="La Ruta [MicroHD 1080p] S01", size=5 * gib, item_type="bundle"),
        SearchResult(release_id="plat", name="La Ruta [A3P] S01 1080p", size=8 * gib, item_type="bundle"),
        SearchResult(release_id="mini", name="La Ruta (Miniserie Completa) S01", size=9 * gib, item_type="bundle"),
    ]
    assert {r.release_id for r in SearchService._filter_and_rank(tv_results, ["La Ruta"], None, 1, None, "tv")} == {
        "mhd",
        "plat",
        "mini",
    }

    movie_results = [
        SearchResult(
            release_id="ext",
            name="El Señor de los Anillos (Edición Extendida) (2001) 1080p.mkv",
            size=10 * gib,
        ),
        SearchResult(
            release_id="loc",
            name="Atlantis El imperio perdido (2001) 1080p.mkv",
            size=4 * gib,
        ),
    ]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank([movie_results[0]], ["El Señor de los Anillos"], "2001", None, None)
    ] == ["ext"]
    # Sin TMDB (un solo alias en inglés), una película con el mismo año y raíz coincidente sigue pasando.
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(
            [movie_results[1]], ["Atlantis: The Lost Empire 2001"], "2001", None, None, "movie"
        )
    ] == ["loc"]


def test_deduplicates_matching_file_and_directory_preferring_tth():
    gib = 1024**3
    results = [
        SearchResult(release_id="dir", name="Atlantis El imperio perdido (2001)", size=6 * gib, item_type="directory"),
        SearchResult(
            release_id="file",
            name="Atlantis El imperio perdido (2001).mkv",
            size=6 * gib + 10 * 1024 * 1024,
            item_type="file",
            tth="TTH",
        ),
    ]
    assert [result.release_id for result in SearchService._deduplicate_file_directories(results)] == ["file"]

    tagged = [
        SearchResult(release_id="file", name="Atlantis (2001).mkv", size=2 * gib, tth="TTH"),
        SearchResult(
            release_id="dir",
            name="Atlantis (2001) {tmdb-10865}",
            size=2 * gib,
            item_type="directory",
        ),
    ]
    assert [result.release_id for result in SearchService._deduplicate_file_directories(tagged)] == ["file"]


async def test_adaptive_search_uses_short_title_and_rejects_small_movie_directory():
    mib = 1024 * 1024

    class Metadata:
        async def details(self, *args):
            return MediaMetadata(
                ["Atlantis: El imperio perdido", "Atlantis: The Lost Empire"],
                "Atlantis: El imperio perdido",
                "Atlantis: The Lost Empire",
                "en",
            )

    class AirDC:
        variants = []

        async def search(self, variants, season, extensions):
            variant = variants[0]
            self.variants.append(variant)
            assert variant == "Atlantis 2001"
            return [
                SearchResult(
                    release_id="soundtrack",
                    name="2001 ATLANTIS. THE LOST EMPIRE. James Newton Howard",
                    size=171 * mib,
                    item_type="directory",
                ),
                *[
                    SearchResult(
                        release_id=str(index),
                        name=f"Atlantis.2001.1080p.Part{index}.mkv",
                        size=900 * mib,
                        tth=f"TTH{index}",
                    )
                    for index in range(5)
                ],
            ]

    class Repository:
        async def save_releases(self, results):
            pass

    air = AirDC()
    service = SearchService(
        cast(Any, air),
        cast(Any, Metadata()),
        cast(Any, Repository()),
        AsyncTTLCache(60, 1, 10),
        Settings(testing=True),
    )
    results = await service.search("Atlantis: The Lost Empire 2001", "2000", None, "10865", None, None, None)
    assert len(results) == 5
    assert all(result.release_id != "soundtrack" for result in results)
    assert air.variants == ["Atlantis 2001"]


def test_language_inference_requires_distinct_localized_title_and_handles_multi():
    results = [
        SearchResult(release_id="1", name="Atlantis El imperio perdido (2001).mkv", size=1),
        SearchResult(release_id="2", name="Atlantis El imperio perdido (2001) Multi.mkv", size=1),
    ]
    SearchService._infer_languages(
        results,
        MediaMetadata(
            ["Atlantis: El imperio perdido", "Atlantis: The Lost Empire"],
            "Atlantis: El imperio perdido",
            "Atlantis: The Lost Empire",
            "en",
        ),
    )
    assert results[0].languages == ["Spanish"]
    assert results[1].languages == ["Spanish", "English"]

    ambiguous = [SearchResult(release_id="x", name="X.2022.Multi.mkv", size=1)]
    SearchService._infer_languages(ambiguous, MediaMetadata(["X"], "X", "X", "en"))
    assert ambiguous[0].languages == []

    spanish_original = [SearchResult(release_id="es1", name="La Ruta [2022] [4K] S01", size=1)]
    SearchService._infer_languages(spanish_original, MediaMetadata(["La Ruta"], "La Ruta", "La Ruta", "es"))
    assert spanish_original[0].languages == ["Spanish"]


async def test_tmdb_resolves_by_imdb_and_query_and_retries_after_failure():
    calls = {"find": 0, "search": 0, "details": 0}
    fail_once = {"active": True}

    def handler(request: httpx.Request):
        if request.url.path == "/3/find/tt0230011":
            calls["find"] += 1
            if fail_once["active"]:
                fail_once["active"] = False
                return httpx.Response(503)
            return httpx.Response(200, json={"movie_results": [{"id": 10865}]})
        if request.url.path == "/3/search/movie":
            calls["search"] += 1
            assert request.url.params["query"] == "Atlantis"
            assert request.url.params["year"] == "2001"
            return httpx.Response(200, json={"results": [{"id": 10865}]})
        if request.url.path == "/3/movie/10865":
            calls["details"] += 1
            return httpx.Response(
                200,
                json={
                    "title": "Atlantis: El imperio perdido",
                    "original_title": "Atlantis: The Lost Empire",
                    "original_language": "en",
                    "alternative_titles": {"titles": []},
                },
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MetadataClient(http, "key", cache_ttl=60, failure_cache_ttl=0, cache_size=2)

    # Un fallo transitorio no queda cacheado indefinidamente.
    assert await client.titles("Fallback", imdb_id="0230011", media_type="movie") == ["Fallback"]
    assert await client.titles("Fallback", imdb_id="tt0230011", media_type="movie") == [
        "Atlantis: El imperio perdido",
        "Atlantis: The Lost Empire",
        "Fallback",
    ]
    assert calls["find"] == 2

    # Resolución por query + año cuando no hay IDs externos.
    by_query = await client.titles("Atlantis 2001", media_type="movie")
    assert by_query[:2] == ["Atlantis: El imperio perdido", "Atlantis: The Lost Empire"]
    assert calls["search"] == 1
    await http.aclose()


async def test_tvmaze_and_tmdb_give_canonical_title_and_year():
    def handler(request: httpx.Request):
        if request.url.path == "/lookup/shows":
            return httpx.Response(200, json={"id": 7, "name": "Bad Monkey", "premiered": "2024-08-14"})
        if request.url.path == "/shows/7/akas":
            return httpx.Response(200, json=[{"name": "Mono Malo", "country": {"code": "ES"}}])
        if request.url.path == "/3/find/tt1":
            return httpx.Response(200, json={"movie_results": [{"id": 5}], "tv_results": []})
        if request.url.path == "/3/movie/5":
            return httpx.Response(
                200,
                json={
                    "title": "Elfo",
                    "original_title": "Elf",
                    "original_language": "en",
                    "release_date": "2003-10-09",
                },
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tv = await MetadataClient(http).details(None, tvdb_id="408436", media_type="tv")
    assert tv.titles == ["Bad Monkey", "Mono Malo"]
    assert (tv.canonical_title, tv.year) == ("Bad Monkey", 2024)
    movie = await MetadataClient(http, "key").details(None, imdb_id="tt1", media_type="movie")
    assert (movie.canonical_title, movie.year) == ("Elf", 2003)
    await http.aclose()


def _timestamp(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())


def _result(name: str, shared: str | None = None) -> SearchResult:
    return SearchResult(
        release_id=str(abs(hash(name)))[:40].ljust(40, "0"),
        name=name,
        size=2 * 1024**3,
        published_at=_timestamp(shared) if shared else 0,
    )


def test_identity_rejects_other_ids_and_homonyms_and_renames_for_sonarr():
    metadata = MediaMetadata(["Genesis", "Génesis"], canonical_title="Genesis", year=2026)
    results = [
        _result("Genesis (2021) {tvdb-393542} S01 1080p WEB DL EAC3 5 1 x264 SPANISH"),
        _result("Genesis (2021) S01 1080p"),
        _result("Génesis S01 1080p WEB DL SPANISH"),
        _result("Genesis (2025) {tvdb-480821} S01 720p"),
        _result("Genesis {tmdb-12} S01 2160p"),
    ]
    kept = SearchService._apply_identity(results, metadata.titles, "tv", metadata, None, None, "480821")
    assert [r.name for r in kept] == [
        "Genesis (2026) S01 1080p WEB DL SPANISH",
        "Genesis (2026) S01 720p",
        "Genesis (2026) S01 2160p",
    ]
    assert [r.source_name for r in kept] == [r.name for r in results[2:]]


def test_identity_uses_canonical_title_and_keeps_names_without_ids():
    metadata = MediaMetadata(["Bad Monkey", "Mono Malo"], canonical_title="Bad Monkey", year=2024)
    names = [
        "Mono Malo (2024) {Tvdb=408436} S01 1080p WEBDL x265 SPANISH",
        "Mono.Malo.2024.S01.1080p",
        "[HDO] Mono Malo - Temporada 1 [1080p]",
        "Bad Monkey (2024) S01 1080p",
        "mоno malo (Mono Malo (2024) {Tvdb=408436}) S01",
    ]
    kept = SearchService._apply_identity(
        [_result(n) for n in names], metadata.titles, "tv", metadata, None, None, "408436"
    )
    assert [r.name for r in kept] == [
        "Bad Monkey (2024) S01 1080p WEBDL x265 SPANISH",
        "Bad Monkey (2024).S01.1080p",
        "Bad Monkey (2024) - Temporada 1 [1080p]",
        "Bad Monkey (2024) S01 1080p",
        "Bad Monkey (2024) S01",
    ]
    assert kept[3].source_name is None
    # Sin ID pedido (búsqueda por texto) no se toca nada.
    untouched = [_result(n) for n in names]
    assert SearchService._apply_identity(untouched, metadata.titles, "tv", metadata, None, None, None) == untouched


def test_identity_for_movies_only_rejects_conflicting_ids():
    metadata = MediaMetadata(["Elf", "Elfo"], canonical_title="Elf", year=2003)
    results = [
        _result("Elf (2003) {imdb-tt0319343} 1080p"),
        _result("Elf (2003) [tmdbid-999] 1080p"),
        _result("Elfo 2003"),
    ]
    kept = SearchService._apply_identity(results, metadata.titles, "movie", metadata, "tt0319343", "10719", None)
    assert [r.name for r in kept] == ["Elf (2003) {imdb-tt0319343} 1080p", "Elfo 2003"]


async def test_search_by_tvdb_id_filters_after_the_shared_cache():
    class Metadata:
        async def details(self, query, imdb_id, tmdb_id, tvdb_id, media_type):
            return MediaMetadata(["Genesis"], canonical_title="Genesis", year=2026 if tvdb_id else None)

    class AirDC:
        calls = 0

        async def search(self, variants, season, extensions):
            self.calls += 1
            return [_result("Genesis (2021) {tvdb-393542} S01 1080p"), _result("Genesis S01 1080p SPANISH")]

    class Repository:
        saved: list[SearchResult] = []

        async def save_releases(self, results):
            self.saved.extend(results)

    repository = Repository()
    air = AirDC()
    service = SearchService(
        cast(Any, air), cast(Any, Metadata()), cast(Any, repository), AsyncTTLCache(60, 1, 10), Settings(testing=True)
    )
    by_id = await service.search(None, "5000", None, None, "480821", 1, None)
    by_query = await service.search("Genesis", "5000", None, None, None, 1, None)
    assert air.calls == 1
    assert [r.name for r in by_id] == ["Genesis (2026) S01 1080p SPANISH"]
    assert len(by_query) == 2
    # El nombre limpio se guarda: es el que verá el ARR como nombre de la descarga.
    assert repository.saved[-1].name == "Genesis (2026) S01 1080p SPANISH"
    assert repository.saved[-1].source_name == "Genesis S01 1080p SPANISH"


def test_identity_writes_spanish_season_markers_as_sonarr_expects():
    metadata = MediaMetadata(["The Rookie"], canonical_title="The Rookie", year=2018)
    names = [
        "The Rookie (2018) T2 [WEB-DL AMZN 1080p h264 Dual DD 5.1 Sub][ShareRip-GrupoHDS]",
        "The Rookie - Temporada 2 [1080p]",
        "The Rookie T3 1080p",
        "The Rookie (2018) S02 1080p",
    ]
    kept = SearchService._apply_identity(
        [_result(n) for n in names], metadata.titles, "tv", metadata, None, None, "350665", 2
    )
    assert [r.name for r in kept] == [
        "The Rookie (2018) S02 [WEB-DL AMZN 1080p h264 Dual DD 5.1 Sub][ShareRip-GrupoHDS]",
        "The Rookie (2018) - S02 [1080p]",
        "The Rookie (2018) T3 1080p",
        "The Rookie (2018) S02 1080p",
    ]


async def test_tmdb_english_title_wins_over_tvmaze_original_title():
    def handler(request: httpx.Request):
        if request.url.path == "/lookup/shows":
            return httpx.Response(200, json={"id": 9, "name": "Gènesi", "premiered": "2026-01-15"})
        if request.url.path == "/shows/9/akas":
            return httpx.Response(200, json=[])
        if request.url.path == "/3/find/480821":
            assert request.url.params["external_source"] == "tvdb_id"
            return httpx.Response(200, json={"movie_results": [], "tv_results": [{"id": 77}]})
        if request.url.path == "/3/tv/77":
            return httpx.Response(
                200,
                json={
                    "name": "Génesis",
                    "original_name": "Gènesi",
                    "original_language": "ca",
                    "first_air_date": "2026-01-15",
                    "translations": {
                        "translations": [
                            {"iso_639_1": "en", "iso_3166_1": "GB", "data": {"name": "Genesis UK"}},
                            {"iso_639_1": "en", "iso_3166_1": "US", "data": {"name": "Genesis"}},
                        ]
                    },
                },
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = await MetadataClient(http, "key").details(None, tvdb_id="480821", media_type="tv")
    assert (metadata.canonical_title, metadata.year) == ("Genesis", 2026)
    assert "Gènesi" in metadata.titles and "Génesis" in metadata.titles
    await http.aclose()


async def test_sonarr_metadata_title_wins_for_series_and_keeps_its_year():
    def handler(request: httpx.Request):
        if request.url.path == "/v1/tvdb/shows/en/480821":
            return httpx.Response(
                200,
                json={
                    "title": "Genesis (2026)",
                    "firstAired": "2026-09-21",
                    "alternativeTitles": [{"title": "Gènesi"}],
                },
            )
        if request.url.path == "/lookup/shows":
            return httpx.Response(200, json={"id": 9, "name": "Gènesi", "premiered": "2026-01-15"})
        if request.url.path == "/shows/9/akas":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = await MetadataClient(http).details(None, tvdb_id="480821", media_type="tv")
    assert (metadata.canonical_title, metadata.year) == ("Genesis (2026)", 2026)
    assert metadata.titles[:2] == ["Gènesi", "Genesis (2026)"]
    kept = SearchService._apply_identity(
        [_result("Génesis S01 1080p NF WEB-DL ESP-CAT", "2026-11-24")],
        metadata.titles,
        "tv",
        metadata,
        None,
        None,
        "480821",
        1,
    )
    assert [r.name for r in kept] == ["Genesis (2026) S01 1080p NF WEB-DL ESP-CAT"]
    kept = SearchService._apply_identity(
        [
            _result("Gènesi (2026) S01 1080p"),
            _result("Gènesi (2026) (2026) S01 WEBDL"),
            _result("Génesis (Gantz Part 1) (2010) (Sub. japonés).mkv"),
            _result("Genesis S01 2023 1080p", "2026-11-24"),
        ],
        metadata.titles,
        "tv",
        metadata,
        None,
        None,
        "480821",
        1,
    )
    assert [r.name for r in kept] == [
        "Genesis (2026) S01 1080p",
        "Genesis (2026) S01 WEBDL",
        "Genesis (2026) S01 2023 1080p",
    ]

    def failing(request: httpx.Request):
        if request.url.path.startswith("/v1/"):
            return httpx.Response(503)
        return httpx.Response(404)

    broken = httpx.AsyncClient(transport=httpx.MockTransport(failing))
    assert (await MetadataClient(broken).details(None, tvdb_id="1", media_type="tv")).canonical_title is None
    await http.aclose()
    await broken.aclose()


def test_identity_for_movies_rejects_a_different_year_after_the_title():
    metadata = MediaMetadata(["La perfecta desconocida", "Complete Unknown"], year=2016)
    results = [
        _result("A Complete Unknown (2024) [2160p WEB-DL HDR10 DV][Dual]"),
        _result("Complete Unknown (2016) 1080p"),
        _result("La perfecta desconocida [BDRip 720p].mkv"),
        _result("Complete.Unknown.2017.1080p"),
        _result("La perfecta desconocida (2025) 1080p"),
    ]
    kept = SearchService._apply_identity(results, metadata.titles, "movie", metadata, "tt4419684", None, None)
    assert [r.name for r in kept] == [
        "Complete Unknown (2016) 1080p",
        "La perfecta desconocida [BDRip 720p].mkv",
        "Complete.Unknown.2017.1080p",
    ]
    # Un año que forma parte del título no cuenta como año de la película.
    odyssey = MediaMetadata(["2001: A Space Odyssey"], year=1968)
    kept = SearchService._apply_identity(
        [_result("2001 A Space Odyssey (1968) 1080p")], odyssey.titles, "movie", odyssey, "tt0062622", None, None
    )
    assert len(kept) == 1


ATTENBOROUGH = [
    "David Attenborough: Una vida en nuestro planeta",
    "David Attenborough: A Life on Our Planet",
]


def test_identity_for_movies_needs_more_than_the_root_of_the_title():
    metadata = MediaMetadata(ATTENBOROUGH, year=2020)
    results = [
        _result("Océanos con David Attenborough (2025) [WEB-DL 2160p DV+HDR10 x265 EAC3 5.1][Dual].mkv"),
        _result("Océanos con David Attenborough [1080p].mkv"),
        _result("Extinción con David Attenborough (2020) 1080p.mkv"),
        _result("David Attenborough [1080p].mkv"),
        _result("David Attenborough (2019) 1080p.mkv"),
        _result("[HDO] David Attenborough (2020) 1080p.mkv"),
        _result("Naturaleza - David Attenborough [1080p] {tmdb-664280}.mkv"),
        _result("David Attenborough - Una vida en nuestro planeta [1080p].mkv"),
        _result("David Attenborough A Life on Our Planet 2020 1080p.mkv"),
    ]
    kept = SearchService._apply_identity(results, metadata.titles, "movie", metadata, None, "664280", None)
    assert [r.name for r in kept] == [r.name for r in results[4:]]
    # Sin año conocido (p. ej. TMDB no responde) no hay con qué comprobarlo: no se descarta nada.
    unknown = MediaMetadata(ATTENBOROUGH)
    assert SearchService._apply_identity(results, unknown.titles, "movie", unknown, None, "664280", None) == results


def test_identity_for_movies_ignores_a_year_that_belongs_to_the_title():
    metadata = MediaMetadata(["Blade Runner 2049"], year=2017)
    results = [
        _result("Blade Runner 2049 (2017) 1080p"),
        _result("Blade Runner 2049 1080p"),
        _result("Blade Runner (1982) 1080p"),
    ]
    kept = SearchService._apply_identity(results, metadata.titles, "movie", metadata, None, "335984", None)
    assert [r.name for r in kept] == ["Blade Runner 2049 (2017) 1080p", "Blade Runner 2049 1080p"]


async def test_movie_search_continues_when_the_root_only_finds_other_movies():
    class Metadata:
        async def details(self, query, imdb_id, tmdb_id, tvdb_id, media_type):
            return MediaMetadata(ATTENBOROUGH, year=2020)

    class AirDC:
        queries: list[str] = []

        async def search(self, variants, season, extensions):
            self.queries.extend(variants)
            if variants == ["David Attenborough"]:
                return [_result(f"Océanos {n} David Attenborough (2025) 1080p.mkv") for n in ("con", "de", "por")]
            return [_result("David Attenborough - Una vida en nuestro planeta (2020) 1080p.mkv")]

    class Repository:
        async def save_releases(self, results):
            pass

    air = AirDC()
    settings = Settings(testing=True, search_min_accepted_results=1)
    service = SearchService(
        cast(Any, air), cast(Any, Metadata()), cast(Any, Repository()), AsyncTTLCache(60, 1, 10), settings
    )
    found = await service.search(None, "2000", None, "664280", None, None, None)
    assert air.queries == ["David Attenborough", "David Attenborough Una vida en nuestro planeta"]
    assert [r.name for r in found] == ["David Attenborough - Una vida en nuestro planeta (2020) 1080p.mkv"]


def _scrubs() -> MediaMetadata:
    return MediaMetadata(
        ["Scrubs", "Scrubs (2026)"],
        canonical_title="Scrubs (2026)",
        year=2026,
        air_dates={1: {1: "2026-02-25"}, 2: {1: "2026-09-30", 9: "2026-12-02"}},
    )


def test_identity_rejects_the_older_series_with_the_same_title_by_its_date():
    metadata = _scrubs()
    results = [
        _result("Scrubs S02 1080p AC3 5 1 x265 SPANISH", "2023-11-27"),
        _result("Scrubs S02 720p"),
        _result("Scrubs (2001) S02 1080p", "2026-11-01"),
        _result("Scrubs T2 1080p", "2026-10-15"),
        _result("Scrubs (2026) S02 2160p", "2023-11-27"),
        _result("Scrubs {tvdb-465690} S02 480p", "2023-11-27"),
    ]
    kept = SearchService._apply_identity(results, metadata.titles, "tv", metadata, None, None, "465690", 2)
    assert [r.name for r in kept] == [
        "Scrubs (2026) S02 1080p",
        "Scrubs (2026) S02 2160p",
        "Scrubs (2026) S02 480p",
    ]


def test_identity_compares_the_air_date_of_the_requested_episode():
    metadata = _scrubs()
    results = [_result("Scrubs - 2x09 [1080p].mkv", "2026-10-01"), _result("Scrubs 2x09 720p.mkv", "2026-12-03")]
    kept = SearchService._apply_identity(results, metadata.titles, "tv", metadata, None, None, "465690", 2, 9)
    assert [r.name for r in kept] == ["Scrubs (2026) 2x09 720p.mkv"]
    # Temporada sin fechas en los metadatos: cuenta el año de estreno de la serie.
    results = [_result("Scrubs S03 1080p", "2023-11-27"), _result("Scrubs S03 720p", "2026-12-20")]
    kept = SearchService._apply_identity(results, metadata.titles, "tv", metadata, None, None, "465690", 3)
    assert [r.name for r in kept] == ["Scrubs (2026) S03 720p"]


def test_identity_does_not_check_dates_when_the_title_is_unique():
    metadata = MediaMetadata(
        ["Prime Target"], canonical_title="Prime Target", year=2025, air_dates={1: {1: "2025-01-22"}}
    )
    results = [_result("Prime Target S01 1080p"), _result("Prime Target S01 720p", "2020-01-01")]
    kept = SearchService._apply_identity(results, metadata.titles, "tv", metadata, None, None, "422598", 1)
    assert [r.name for r in kept] == ["Prime Target (2025) S01 1080p", "Prime Target (2025) S01 720p"]


async def test_sonarr_metadata_gives_the_air_dates_and_tells_shared_titles():
    def handler(request: httpx.Request):
        if request.url.path == "/v1/tvdb/shows/en/465690":
            return httpx.Response(
                200,
                json={
                    "title": "Scrubs (2026)",
                    "firstAired": "2026-02-25",
                    "episodes": [
                        {"seasonNumber": 2, "episodeNumber": 1, "airDate": "2026-09-30"},
                        {"seasonNumber": 2, "episodeNumber": 2},
                    ],
                },
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    metadata = await MetadataClient(http).details(None, tvdb_id="465690", media_type="tv")
    assert metadata.shares_title
    assert metadata.air_dates == {2: {1: "2026-09-30"}}
    assert not MediaMetadata(canonical_title="Scrubs").shares_title
    await http.aclose()


def _kept(names: list[str], metadata: MediaMetadata, media_type: str = "movie", season: int | None = None) -> list[str]:
    """Pasa los nombres por los dos filtros, como una búsqueda por ID."""
    ranked = SearchService._filter_and_rank([_result(n) for n in names], metadata.titles, None, None, None, media_type)
    ids = (None, None, "1") if media_type == "tv" else (None, "1", None)
    kept = SearchService._apply_identity(ranked, metadata.titles, media_type, metadata, *ids, season)
    return sorted(r.source_name or r.name for r in kept)


def test_movie_title_ending_in_a_number_needs_it_or_the_release_year_or_the_id():
    good = [
        "Blade Runner (2017) 1080p.mkv",
        "Blade Runner 2049 (2017) 1080p.mkv",
        "Blade Runner 2049 [1080p].mkv",
        "Blade Runner [1080p] {tmdb-1}.mkv",
        "[Blade Runner 2017] Blade Runner 2049 (2017) [BDremux].mkv",
    ]
    bad = ["Blade Runner - [1080p].mkv", "Blade Runner (1982) [1080p].mkv"]
    metadata = MediaMetadata(["Blade Runner 2049"], year=2017)
    assert _kept(good + bad, metadata) == sorted(good)
    # Si la película también se titula sin el número, no se exige.
    both = MediaMetadata(["Death Race 2000", "Death Race"], year=1975)
    assert _kept(["Death Race [1080p].mkv"], both) == ["Death Race [1080p].mkv"]
    # El número al principio no se exige: el resto del título ya la distingue.
    odyssey = MediaMetadata(["2001: A Space Odyssey"], year=1968)
    names = ["2001 A Space Odyssey [1080p].mkv", "A Space Odyssey [1080p].mkv"]
    assert _kept(names, odyssey) == names


def test_movie_titled_with_just_a_year_is_found():
    good = [
        "1917 (2019) [1080p].mkv",
        "1917.2019.1080p.mkv",
        "[HDO] 1917 (2020) 1080p.mkv",
        "1917 [1080p] {tmdb-1}.mkv",
    ]
    bad = ["1917 [1080p].mkv", "El inmigrante (1917) 1080p.mkv", "1917 (1970) 1080p.mkv", "El inmigrante 1917 2019.mkv"]
    assert _kept(good + bad, MediaMetadata(["1917"], year=2019)) == sorted(good)
    same = MediaMetadata(["1984"], year=1984)
    assert _kept(["1984 (1984) 1080p.mkv", "1984 [1080p].mkv"], same) == ["1984 (1984) 1080p.mkv"]


def test_series_with_a_year_in_the_title_are_found():
    metadata = MediaMetadata(["1923"], canonical_title="1923", year=2022)
    names = ["1923 (2022) S01 1080p", "1923 S01 1080p", "Otra cosa 1923 S01 1080p"]
    assert _kept(names, metadata, "tv", 1) == names[:2]
    space = MediaMetadata(["Space: 1999"], canonical_title="Space: 1999", year=1975)
    names = ["Space 1999 (1975) S01 1080p", "Space 1999 S01 720p"]
    assert _kept(names, space, "tv", 1) == names


async def test_movie_titled_with_just_a_year_is_searched_with_its_release_year(caplog):
    class Metadata:
        async def details(self, query, imdb_id, tmdb_id, tvdb_id, media_type):
            return MediaMetadata(["2012"], year=2009)

    class AirDC:
        queries: list[str] = []

        async def search(self, variants, season, extensions):
            self.queries.extend(variants)
            return [_result("2012 (2009) 1080p.mkv"), _result("2012 (2012) 1080p.mkv", "2020-05-01")]

    class Repository:
        async def save_releases(self, results):
            pass

    air = AirDC()
    service = SearchService(
        cast(Any, air), cast(Any, Metadata()), cast(Any, Repository()), AsyncTTLCache(60, 1, 10), Settings(testing=True)
    )
    with caplog.at_level("INFO"):
        found = await service.search(None, "2000", None, "14161", None, None, None)
    assert air.queries == ["2012 2009", "2012"]
    assert [r.name for r in found] == ["2012 (2009) 1080p.mkv"]
    assert "Descartado motivo=year compartido=2020-05-01 nombre='2012 (2012) 1080p.mkv'" in caplog.text


def test_a_year_in_brackets_in_an_alias_does_not_hide_the_homonym(caplog):
    metadata = MediaMetadata(["Ghosts (US)", "Ghosts (2019)"], canonical_title="Ghosts (US)", year=2021)
    with caplog.at_level("INFO"):
        assert _kept(["Ghosts (2019) S01 1080p", "Fantasmas S01"], metadata, "tv", 1) == []
    assert "motivo=title total=1 muestra=['Fantasmas S01']" in caplog.text
