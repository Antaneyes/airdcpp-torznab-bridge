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

        async def search(self, variants, season, extensions, folder_filter=None):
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

        async def search(self, variants, season, extensions, folder_filter=None):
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
        SearchResult(
            release_id="bad1", name="La ruta del dinero S01 1080p DTS 5 1", size=43 * gib, item_type="bundle"
        ),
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

        async def search(self, variants, season, extensions, folder_filter=None):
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


def test_real_hub_edge_cases_prefixes_sequels_years_ids_and_languages():
    gib = 1024**3

    # 1. Prefijos [Ciclo ...] / [Marvel ...] aceptados y [WALL-E 2008.2] BURN-E / Venom rechazados.
    matrix_results = [
        SearchResult(
            release_id="ciclo",
            name="[Ciclo Keanu Reeves] - Matrix (1999) [Master 4K] [BDremux 1080p] {tmdb-603}.mkv",
            size=32 * gib,
            tth="T1",
        ),
        SearchResult(
            release_id="m1",
            name="[Matrix 1] Matrix (1999) [BDremux][DTS DUAL][HDSpain].mkv",
            size=31 * gib,
            tth="T2",
        ),
        SearchResult(
            release_id="roman",
            name="Matrix I [1999][1080p][Bluray][x264-WiKi][Dual+Subs].mkv",
            size=13 * gib,
            tth="T3",
        ),
    ]
    kept = SearchService._filter_and_rank(matrix_results, ["Matrix", "The Matrix"], "1999", None, None, "movie")
    assert {r.release_id for r in kept} == {"ciclo", "m1", "roman"}

    false_pos = [
        SearchResult(
            release_id="burne",
            name="[WALL-E 2008.2] BURN-E (2008) [1080p][AC3 5.1 DUAL][HDSpain].mkv",
            size=1 * gib,
            tth="T4",
        ),
        SearchResult(
            release_id="venom",
            name="[Marvel Spider-Man 2018] Venom (2018) [Remux HEVC 2160p DV].mkv",
            size=40 * gib,
            tth="T5",
        ),
    ]
    assert SearchService._filter_and_rank([false_pos[0]], ["WALL·E"], "2008", None, None, "movie") == []
    assert (
        SearchService._filter_and_rank(
            [false_pos[1]], ["Spider-Man: Un nuevo universo", "Spider-Man: Into the Spider-Verse"], "2018", None, None
        )
        == []
    )

    # 2. Disney Gallery no puede pasar como The Mandalorian, ni Extras como temporada.
    tv_fp = [
        SearchResult(
            release_id="gallery",
            name="Disney Gallery - Star Wars - The Mandalorian S01E01.1080p.mkv",
            size=2 * gib,
            tth="T6",
        ),
        SearchResult(
            release_id="extras",
            name="Breaking Bad T1 - Extras [BDRip 720p x264 AC3 2.0 VOSE]",
            size=2 * gib,
            item_type="directory",
        ),
    ]
    assert (
        SearchService._filter_and_rank([tv_fp[0]], ["The Mandalorian", "Star Wars: The Mandalorian"], None, 1, 1, "tv")
        == []
    )
    assert SearchService._filter_and_rank([tv_fp[1]], ["Breaking Bad"], None, 1, None, "tv") == []

    # 3. Películas con título numérico ("1917" por TMDB ID sin q) y equivalencias ("Parte dos" <-> "Parte 2").
    year_title = [SearchResult(release_id="y1917", name="1917 (2019) 1080p.mkv", size=6 * gib, tth="T7")]
    ranked_1917 = SearchService._filter_and_rank(year_title, ["1917"], "2019", None, None, "movie")
    assert [r.release_id for r in ranked_1917] == ["y1917"]
    dune_num = [SearchResult(release_id="d2", name="Dune. Parte 2 (2024).mkv", size=8 * gib, tth="T8")]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(dune_num, ["Dune: Parte dos", "Dune: Part Two"], "2024", None, None)
    ] == ["d2"]

    # 4. IDs externos conflictivos y año de estreno en series (Shogun 1980 vs Shōgun 2024).
    shogun = [
        SearchResult(release_id="s1980", name="Shogun (1980) S01", size=5 * gib, item_type="bundle"),
        SearchResult(
            release_id="s1980id",
            name="Shogun (1980) {tvdb-80284} S01 720p",
            size=7 * gib,
            item_type="bundle",
        ),
        SearchResult(release_id="s2024", name="Shogun (2024) S01 2160p", size=60 * gib, item_type="bundle"),
    ]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(
            shogun,
            ["Shōgun"],
            None,
            1,
            None,
            "tv",
            tv_first_air_year="2024",
            expected_ids={"tvdb": "392184"},
        )
    ] == ["s2024"]

    # 5. No añadir Spanish a un lanzamiento que declara explícitamente solo inglés.
    en_only = [SearchResult(release_id="en", name="Seven (1995) [2160p AV1 EN ac3 5.0, EN ac3 2.0].mkv", size=9 * gib)]
    SearchService._infer_languages(en_only, MediaMetadata(["Seven", "Se7en"], "Seven", "Se7en", "en"))
    assert en_only[0].languages == ["English"]

    # 6. Deduplicación por misma carpeta padre y prefijo [Atlantis 2001].
    dedup = [
        SearchResult(
            release_id="f",
            name="[Atlantis 2001] Atlantis. El imperio perdido (2001).mkv",
            size=19 * gib,
            item_type="file",
            tth="T9",
            source_cid="C1",
            source_path=(
                "/Movies/Atlantis. El imperio perdido (2001)/"
                "[Atlantis 2001] Atlantis. El imperio perdido (2001).mkv"
            ),
        ),
        SearchResult(
            release_id="d",
            name="Atlantis. El imperio perdido (2001)",
            size=19 * gib,
            item_type="directory",
            source_cid="C1",
            source_path="/Movies/Atlantis. El imperio perdido (2001)/",
        ),
    ]
    assert [r.release_id for r in SearchService._deduplicate_file_directories(dedup)] == ["f"]

    # 7. Carpetas de banda sonora (OST/FLAC) descartadas en búsquedas de temporada TV.
    ost = [
        SearchResult(
            release_id="ost1",
            name="Game of Thrones  Season 1  (2011) OST",
            size=80 * 1024 * 1024,
            item_type="directory",
        ),
        SearchResult(
            release_id="ost2",
            name="Game of Thrones - Season 1 soundtrack [FLAC]",
            size=310 * 1024 * 1024,
            item_type="directory",
        ),
    ]
    assert SearchService._filter_and_rank(ost, ["Game of Thrones"], None, 1, None, "tv") == []


async def test_metadata_resolves_tvdb_via_tmdb_and_falls_back_in_tvmaze():
    def handler(request: httpx.Request):
        if request.url.path == "/3/find/tt0214341":
            return httpx.Response(200, json={"movie_results": [], "tv_results": []})
        if request.url.path == "/3/find/81472":
            assert request.url.params["external_source"] == "tvdb_id"
            return httpx.Response(200, json={"tv_results": [{"id": 12971}]})
        if request.url.path == "/3/tv/12971":
            return httpx.Response(
                200,
                json={
                    "name": "Dragon Ball Z",
                    "original_name": "ドラゴンボールZ",
                    "original_language": "ja",
                    "first_air_date": "1989-04-26",
                    "alternative_titles": {"results": []},
                },
            )
        if request.url.path == "/lookup/shows":
            if request.url.params.get("imdb") == "tt0214341":
                return httpx.Response(404)
            if request.url.params.get("thetvdb") == "81472":
                return httpx.Response(200, json={"id": 210, "name": "Dragon Ball Z", "premiered": "1989-04-26"})
        if request.url.path == "/shows/210/akas":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MetadataClient(http, "key")
    md = await client.details(None, imdb_id="tt0214341", tvdb_id="81472", media_type="tv")
    assert "Dragon Ball Z" in md.titles
    assert md.year == "1989"
    assert md.tmdb_id == "12971"
    await http.aclose()


async def test_tv_query_with_year_does_not_require_year_in_release_name():
    gib = 1024**3

    class Metadata:
        async def details(self, *args):
            return MediaMetadata(["Shōgun", "Shogun 2024"], "Shōgun", "Shōgun", "en", "2024", "126308")

    class AirDC:
        async def search(self, variants, season, extensions, folder_filter=None):
            return [
                SearchResult(release_id="new", name="Shogun.S01.2160p.WEB-DL", size=60 * gib, item_type="directory"),
                SearchResult(release_id="old", name="Shogun (1980) S01", size=5 * gib, item_type="bundle"),
            ]

    class Repository:
        async def save_releases(self, results):
            pass

    service = SearchService(
        cast(Any, AirDC()),
        cast(Any, Metadata()),
        cast(Any, Repository()),
        AsyncTTLCache(60, 1, 10),
        Settings(testing=True),
    )
    results = await service.search("Shogun 2024", "5000", None, None, None, 1, None)
    assert [r.release_id for r in results] == ["new"]
