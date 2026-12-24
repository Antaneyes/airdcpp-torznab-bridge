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


async def test_tvmaze_ignores_null_country_non_latin_akas_and_search_variants_skips_non_latin():
    from app.utils.text import search_variants

    def handler(request: httpx.Request):
        if request.url.path == "/lookup/shows":
            return httpx.Response(200, json={"id": 169, "name": "Breaking Bad", "premiered": "2008-01-20"})
        if request.url.path == "/shows/169/akas":
            return httpx.Response(
                200,
                json=[
                    {"name": "שובר שורות", "country": None},
                    {"name": "Breaking Bad", "country": {"code": "ES"}},
                ],
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = MetadataClient(http)
    md = await client.details(None, imdb_id="tt0903747", tvdb_id="81189", media_type="tv")
    assert "שובר שורות" not in md.titles
    assert search_variants(["One Piece", "ワンピース", "שובר שורות"]) == ["One Piece"]
    await http.aclose()


def test_round3_filters_apostrophe_acronyms_retitle_tv_year_and_double_episode():
    gib = 1024**3

    # Apóstrofo colapsado: "Ocean's Eleven" -> acepta "Oceans Eleven"
    oceans = [SearchResult(release_id="oc1", name="Oceans Eleven. Hagan juego (2001).mkv", size=3 * gib, tth="O1")]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(
            oceans, ["Ocean's Eleven. Hagan juego", "Ocean's Eleven"], "2001", None, None, "movie"
        )
    ] == ["oc1"]

    # Siglas con puntos: "E.T." / "A.I." -> acepta "ET" / "AI"
    acronyms = [
        SearchResult(release_id="et1", name="ET El Extraterrestre DTS-HD 7.1 1982.mkv", size=20 * gib, tth="E1"),
    ]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(acronyms, ["E.T., el extraterrestre"], "1982", None, None, "movie")
    ] == ["et1"]

    # Star Wars (1977) Episodio IV + bypass por [tmdb=11] y unión de alias
    sw_items = [
        SearchResult(
            release_id="sw_id",
            name="La guerra de las galaxias Episodio IV (1977) [tmdb=11] 1080p.mkv",
            size=14 * gib,
            tth="S1",
        ),
        SearchResult(
            release_id="sw_full",
            name="La guerra de las galaxias. Episodio IV - Una nueva esperanza (1977) [4K UHDRip 2160p].mkv",
            size=31 * gib,
            tth="S2",
        ),
    ]
    sw_kept = SearchService._filter_and_rank(
        sw_items,
        ["La guerra de las galaxias", "Star Wars", "Star Wars: Episodio IV – Una nueva esperanza"],
        "1977",
        None,
        None,
        "movie",
        expected_ids={"tmdb": "11"},
    )
    assert {r.release_id for r in sw_kept} == {"sw_id", "sw_full"}

    # Prefijo "La saga Crepúsculo" -> acepta "Crepusculo Amanecer Parte 1 (2011)"
    twilight = [
        SearchResult(
            release_id="tw1",
            name="Crepusculo Amanecer Parte 1 (2011) [BDremux 1080p].mkv",
            size=26 * gib,
            tth="T1",
        )
    ]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(
            twilight, ["La saga Crepúsculo: Amanecer - Parte 1"], "2011", None, None, "movie"
        )
    ] == ["tw1"]

    # TV year collision: One Piece (1999) rechaza One Piece (2023) S01
    one_piece = [
        SearchResult(release_id="op1999", name="One Piece (1999) S01 1080p", size=3 * gib, item_type="bundle"),
        SearchResult(
            release_id="op2023", name="One Piece (2023) S01 [NF WEB-DL]", size=22 * gib, item_type="directory"
        ),
    ]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(
            one_piece, ["One Piece"], None, 1, None, "tv", tv_first_air_year="1999"
        )
    ] == ["op1999"]

    # Episodios combinados: Friends 10X17x18 coincide buscando S10E18
    friends_ep = [
        SearchResult(
            release_id="fr18",
            name="Friends 10X17x18 El ultimo [1080p x265].mkv",
            size=1 * gib,
            tth="F1",
        )
    ]
    assert [
        r.release_id for r in SearchService._filter_and_rank(friends_ep, ["Friends"], None, 10, 18, "tv")
    ] == ["fr18"]

    # Una subcarpeta genérica "Season 1" no debe colarse por tener [tvdb=...] solo en source_path
    bare_season = [
        SearchResult(
            release_id="bare_s1",
            name="Season 1",
            size=36 * gib,
            item_type="directory",
            source_path="/Series/Cómo conocí a vuestra madre (2005) [tvdb=75760]/Season 1/",
        )
    ]
    assert (
        SearchService._filter_and_rank(
            bare_season, ["Cómo conocí a vuestra madre"], None, 1, None, "tv", expected_ids={"tvdb": "75760"}
        )
        == []
    )


def test_format_arr_release_title_normalizes_movies_tv_qualities_and_spanish():
    from app.utils.text import format_arr_release_title

    # Película con prefijo [Ciclo], BDremux sin resolución y sin SPANISH explícito
    t1 = format_arr_release_title(
        "[Ciclo Keanu Reeves] - Matrix (1999) [BDremux][DTS DUAL][GrupoHDS].mkv",
        item_type="file",
        media_type="movie",
        year="1999",
        languages=["Spanish"],
        titles=["Matrix"],
    )
    assert t1 == "Matrix (1999) [BDRemux 1080p][DTS DUAL][GrupoHDS] SPANISH.mkv"

    # Película con m2160p, BRM1080 y número de saga al principio (pero 1917 se respeta)
    t2 = format_arr_release_title(
        "03. Dune Parte Dos (2024) BRM1080.mkv",
        item_type="file",
        media_type="movie",
        year="2024",
        languages=["Spanish"],
        titles=["Dune: Parte dos"],
    )
    assert t2 == "Dune Parte Dos (2024) BluRay mHD 1080p SPANISH.mkv"

    t_num = format_arr_release_title(
        "1917 (2019) [m2160p, x265].mkv",
        item_type="file",
        media_type="movie",
        year="2019",
        languages=["Spanish"],
        titles=["1917"],
    )
    assert t_num == "1917 (2019) [mHD 2160p, x265] SPANISH.mkv"

    # Si ya trae un año entre paréntesis (p. ej. 300 (2006) vs TMDB 2007), no duplicar año
    t_dup_y = format_arr_release_title(
        "300 (2006).mkv",
        item_type="file",
        media_type="movie",
        year="2007",
        languages=[],
        titles=["300"],
    )
    assert t_dup_y == "300 (2006).mkv"

    # Serie española con [MEGAPACK], T1, {tmdb-...} y año de alias español
    t3 = format_arr_release_title(
        "[MEGAPACK] Cómo conocí a vuestra madre (2005) {tmdb-1100} - T1 [WEB-DL 1080p x264 Dual][GrupoHDS]",
        item_type="directory",
        media_type="tv",
        season=1,
        languages=["Spanish"],
        titles=["Cómo conocí a vuestra madre"],
        strip_tv_year=True,
    )
    assert t3 == "Cómo conocí a vuestra madre S01 [WEB-DL 1080p x264 Dual][GrupoHDS] SPANISH"

    # Serie 4K con [2024] [4KHDR] delante de S01 y ONE PIECE (2023) {tvdb-...}
    t4 = format_arr_release_title(
        "Fallout [2024] [4KHDR] S01",
        item_type="bundle",
        media_type="tv",
        season=1,
        languages=[],
        titles=["Fallout"],
        strip_tv_year=False,
    )
    assert t4 == "Fallout (2024) S01 2160p HDR"

    t5 = format_arr_release_title(
        "ONE PIECE (2023) {tvdb-392276} S01 2160p WEB-DL EAC3 5.1 x265 SPANISH",
        item_type="bundle",
        media_type="tv",
        season=1,
        languages=["Spanish"],
        titles=["ONE PIECE"],
        strip_tv_year=False,
    )
    assert t5 == "ONE PIECE (2023) S01 2160p WEB-DL EAC3 5.1 x265 SPANISH"

    # Renombrado canónico SkyHook para evitar importBlocked en Sonarr (conserva calidades, CF y SPANISH)
    t6 = format_arr_release_title(
        "Mono Malo (2024) {Tvdb=408436} S01 1080p WEBDL x265 [GrupoHDS]",
        item_type="bundle",
        media_type="tv",
        season=1,
        languages=["Spanish"],
        titles=["Mono Malo", "Bad Monkey"],
        canonical_tv_title="Bad Monkey",
        tv_year="2024",
    )
    assert t6 == "Bad Monkey (2024) S01 1080p WEBDL x265 [GrupoHDS] SPANISH"

    # Episodio suelto con título español -> canónico SkyHook + SPANISH
    t7 = format_arr_release_title(
        "Machos alfa S05E01 [NF WEB-DL 1080p AVC ES DD+ Atmos 5.1][HDO].mkv",
        item_type="file",
        media_type="tv",
        season=5,
        episode=1,
        languages=["Spanish"],
        titles=["Machos alfa", "Alpha Males"],
        canonical_tv_title="Alpha Males",
        tv_year="2022",
    )
    assert t7 == "Alpha Males (2022) S05E01 [NF WEB-DL 1080p AVC ES DD+ Atmos 5.1][HDO] SPANISH.mkv"

    # Ghosts (US) ya incluye desambiguador (US): no duplicar año
    t8 = format_arr_release_title(
        "Fantasmas (2021) T1 [WEB-DL 1080p]",
        item_type="directory",
        media_type="tv",
        season=1,
        languages=["Spanish"],
        titles=["Fantasmas", "Ghosts (US)"],
        canonical_tv_title="Ghosts (US)",
        tv_year="2021",
    )
    assert t8 == "Ghosts (US) S01 [WEB-DL 1080p] SPANISH"

    # Resolución suelta sin 'p' tras marcador de episodio/año (Bright.Minds.7x02.1080.mkv -> 1080p)
    t9 = format_arr_release_title(
        "Bright.Minds.7x02.1080.mkv",
        item_type="file",
        media_type="tv",
        season=7,
        episode=2,
        languages=["Spanish"],
        titles=["Bright Minds"],
    )
    assert t9 == "Bright.Minds.7x02.1080p SPANISH.mkv"

    # Película sin año en el nombre original: insertar (YYYY) tras el título y antes de [...]/tags técnicos
    # para que Radarr parsee Título+Año (movieMatchType=Title) y no bloquee el auto-import (importBlocked).
    t10 = format_arr_release_title(
        "Primetime [WEB-DL 1080p x264 EAC3 5.1][Dual][Subs].mkv",
        item_type="file",
        media_type="movie",
        year="2026",
        languages=["Spanish"],
        titles=["Primetime"],
    )
    assert t10 == "Primetime (2026) [WEB-DL 1080p x264 EAC3 5.1][Dual][Subs] SPANISH.mkv"

    t11 = format_arr_release_title(
        "El.Padrino.1080p.BluRay.x264.mkv",
        item_type="file",
        media_type="movie",
        year="1972",
        languages=["Spanish"],
        titles=["El Padrino"],
    )
    assert t11 == "El.Padrino (1972) 1080p.BluRay.x264 SPANISH.mkv"


async def test_issue18_and_pr17_skyhook_air_date_homonym_protection():
    from datetime import UTC, datetime

    gib = 1024**3

    # Issue #18 Caso 1: "Si es martes, es asesinato" y "Perdidos en el espacio" no pasan por 'es'/'en'
    tangerines = [
        SearchResult(release_id="bad_si", name="Si es martes, es asesinato S01E01.mkv", size=1 * gib, tth="A"),
        SearchResult(release_id="ok_mand", name="Si la vida te da mandarinas S01E01.mkv", size=1 * gib, tth="B"),
    ]
    assert [
        r.release_id
        for r in SearchService._filter_and_rank(
            tangerines, ["Si la vida te da mandarinas", "When Life Gives You Tangerines"], None, 1, 1, "tv"
        )
    ] == ["ok_mand"]

    perdidos = [
        SearchResult(release_id="bad_en", name="Perdidos en el espacio S01 1080p", size=10 * gib, item_type="bundle"),
        SearchResult(release_id="ok_lost", name="Perdidos (2004) S01 1080p", size=15 * gib, item_type="bundle"),
    ]
    assert [
        r.release_id for r in SearchService._filter_and_rank(perdidos, ["Perdidos", "Lost"], None, 1, None, "tv")
    ] == ["ok_lost"]

    # PR #17: SkyHook metadata (canonical_title + air_dates + shares_title) + filtro por fecha de emisión
    def handler(request: httpx.Request):
        if request.url.path == "/v1/tvdb/shows/en/392276":
            return httpx.Response(
                200,
                json={
                    "title": "ONE PIECE (2023)",
                    "firstAired": "2023-08-31",
                    "episodes": [{"seasonNumber": 1, "episodeNumber": 1, "airDate": "2023-08-31"}],
                },
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    md = await MetadataClient(http).details(None, tvdb_id="392276", media_type="tv")
    assert md.canonical_title == "ONE PIECE (2023)"
    assert md.shares_title is True
    assert md.air_dates == {1: {1: "2023-08-31"}}
    await http.aclose()

    old_ts = int(datetime(2021, 5, 1, tzinfo=UTC).timestamp())
    new_ts = int(datetime(2023, 9, 5, tzinfo=UTC).timestamp())
    op_items = [
        SearchResult(
            release_id="anime_old", name="One Piece S01 1080p", size=10 * gib, item_type="bundle", published_at=old_ts
        ),
        SearchResult(
            release_id="live_new", name="One Piece S01 1080p", size=20 * gib, item_type="bundle", published_at=new_ts
        ),
        # Sin fecha (published_at=0): no se descarta en falso
        SearchResult(release_id="no_ts", name="One Piece S01 1080p", size=20 * gib, item_type="bundle", published_at=0),
    ]
    kept = SearchService._filter_and_rank(
        op_items, ["One Piece"], None, 1, None, "tv", tv_first_air_year="2023", metadata=md
    )
    assert {r.release_id for r in kept} == {"live_new", "no_ts"}


async def test_homonymous_tv_series_do_not_collide_in_cache():
    gib = 1024**3

    class Metadata:
        async def details(self, query, imdb_id, tmdb_id, tvdb_id, media_type):
            if tvdb_id == "1980":
                return MediaMetadata(["Shōgun"], "Shōgun", "Shōgun", "en", "1980", None, "Shōgun (1980)")
            return MediaMetadata(["Shōgun"], "Shōgun", "Shōgun", "en", "2024", None, "Shōgun (2024)")

    class AirDC:
        calls = 0

        async def search(self, variants, season, extensions, folder_filter=None):
            self.calls += 1
            return [
                SearchResult(release_id="old", name="Shogun (1980) S01 720p", size=5 * gib, item_type="bundle"),
                SearchResult(release_id="new", name="Shogun (2024) S01 2160p", size=40 * gib, item_type="bundle"),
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
        Settings(testing=True, search_min_accepted_results=1),
    )
    r_1980 = await service.search(None, "5000", None, None, "1980", 1, None)
    r_2024 = await service.search(None, "5000", None, None, "2024", 1, None)
    assert [r.release_id for r in r_1980] == ["old"]
    assert [r.release_id for r in r_2024] == ["new"]
    assert air.calls == 2


def test_season_folder_filter_accepts_confirmed_external_id_with_subtitle():
    folder_filter = SearchService._season_folder_filter(
        ["Cazadores de sombras", "Shadowhunters"],
        "2016",
        {"tvdb": "295837"},
        season=2,
    )
    assert folder_filter({"name": "Cazadores de sombras {tvdb-295837}", "path": "/Series/Cazadores/"})
    assert folder_filter(
        {"name": "Cazadores de sombras - The Mortal Instruments {tvdb-295837}", "path": "/Series/Cazadores/"}
    )
    # No debe aceptar una carpeta genérica "Season 2" solo porque el ID esté en el path padre.
    assert not folder_filter({"name": "Season 2", "path": "/Series/Cazadores de sombras {tvdb-295837}/Season 2/"})
    # Y sí debe rechazar un ID externo en conflicto.
    assert not folder_filter({"name": "Cazadores de sombras {tvdb-999999}", "path": "/Series/Cazadores/"})


def test_movie_year_inserted_before_tech_tags_for_radarr():
    from app.utils.text import format_arr_release_title

    t1 = format_arr_release_title(
        "Primetime [WEB-DL 1080p x264 EAC3 5.1][Dual][Subs].mkv",
        item_type="file",
        media_type="movie",
        year="2026",
        languages=["Spanish"],
        titles=["Primetime"],
    )
    assert t1 == "Primetime (2026) [WEB-DL 1080p x264 EAC3 5.1][Dual][Subs] SPANISH.mkv"

    t2 = format_arr_release_title(
        "El.Padrino.1080p.BluRay.x264.mkv",
        item_type="file",
        media_type="movie",
        year="1972",
        languages=["Spanish"],
        titles=["El Padrino"],
    )
    assert t2 == "El.Padrino (1972) 1080p.BluRay.x264 SPANISH.mkv"

    # Paréntesis no técnicos del título se preservan delante del año.
    t3 = format_arr_release_title(
        "El Padrino (Parte II) [1080p BluRay Dual].mkv",
        item_type="file",
        media_type="movie",
        year="1974",
        languages=["Spanish"],
        titles=["El Padrino: Parte II"],
    )
    assert t3 == "El Padrino (Parte II) (1974) [1080p BluRay Dual] SPANISH.mkv"


def test_has_latin_script_rejects_non_latin_with_digits_and_search_variants_block_order():
    from app.utils.text import has_latin_script, search_variants

    # Conserva títulos puramente numéricos, pero descarta CJK/cirílico con números.
    assert has_latin_script("1917") is True
    assert has_latin_script("300") is True
    assert has_latin_script("9-1-1") is True
    assert has_latin_script("ゴジラ-0.0") is False
    assert has_latin_script("進撃の巨人 2") is False
    assert has_latin_script("Остров 2026") is False

    godzilla = search_variants(["Godzilla Minus Zero", "ゴジラ-0.0"], "2026")
    assert godzilla == ["Godzilla Minus Zero 2026", "Godzilla Minus Zero"]

    # Subcadena agnóstica de tildes primero (cubre con+sin tilde en 1 búsqueda), luego inglés y red de seguridad.
    runner = search_variants(["Entrega al límite", "Runner"], "2026")
    assert runner[:4] == [
        "Entrega al mite 2026",
        "Runner 2026",
        "Entrega al límite 2026",
        "Entrega al mite",
    ]

    # La ñ se conserva intacta para no quemar consultas con 'senor' (0 resultados en ADC).
    lotr = search_variants(["El señor de los anillos", "The Lord of the Rings"], "2001")
    assert all("senor" not in v.lower() for v in lotr)
    assert lotr[:2] == ["El señor de los anillos 2001", "The Lord of the Rings 2001"]

    # Series con tildes: subcadena agnóstica + inglés en los 2 primeros slots, exacto detrás como fallback.
    himym = search_variants(["Cómo conocí a vuestra madre", "How I Met Your Mother"])
    assert himym[:3] == [
        "conoc a vuestra madre",
        "How I Met Your Mother",
        "Cómo conocí a vuestra madre",
    ]


async def test_episode_search_interleaves_sxee_for_primary_titles():
    class Metadata:
        async def details(self, query, imdb_id, tmdb_id, tvdb_id, media_type):
            return MediaMetadata(
                titles=["Bright Minds", "Astrid et Raphaëlle", "Astrid: Murder in Paris"],
                canonical_title="Astrid: Murder in Paris",
                year="2020",
            )

    seen_variants: list[str] = []

    class AirDC:
        async def search(self, variants, season, extensions, folder_filter=None):
            seen_variants.extend(variants)
            if variants == ["Bright Minds 7x02"]:
                return [
                    SearchResult(
                        release_id="c" * 40,
                        name="Bright.Minds.7x02.1080.mkv",
                        size=2 * 1024**3,
                        item_type="file",
                        tth="TTH7X02",
                    )
                ]
            return []

    class Repository:
        async def save_releases(self, results):
            pass

    service = SearchService(
        cast(Any, AirDC()),
        cast(Any, Metadata()),
        cast(Any, Repository()),
        AsyncTTLCache(60, 1, 10),
        Settings(testing=True, search_max_variants=4, search_min_accepted_results=5),
    )
    results = await service.search(None, "5000", None, None, "370000", 7, 2)
    assert seen_variants == [
        "Bright Minds S07E02",
        "Astrid et Rapha S07E02",
        "Bright Minds 7x02",
        "Astrid et Rapha 7x02",
    ]
    assert len(results) == 1
    assert "1080p" in results[0].name
