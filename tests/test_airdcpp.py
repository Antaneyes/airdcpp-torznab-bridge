import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.models import SearchResult
from app.services.airdcpp import AirDCClient, AirDCError


def make_client(handler):
    settings = Settings(
        testing=True,
        airdcpp_url="http://airdcpp",
        airdcpp_user="user",
        airdcpp_pass=SecretStr("pass"),
        search_poll_interval=0.1,
        search_timeout=2,
        search_stable_cycles=1,
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AirDCClient(http, settings), http


async def test_search_download_remove_and_health():
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path == "/api/v1/hubs":
            return httpx.Response(200, json=[])
        if path == "/api/v1/queue/bundles/0/1000":
            return httpx.Response(200, json=[{"id": 8}])
        if path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 42})
        if path.endswith("/hub_search"):
            return httpx.Response(204)
        if "/results/0/" in path:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "name": "Movie.mkv",
                        "size": 100,
                        "tth": "TTH",
                        "time": 1_403_129_739,
                        "hits": 4,
                        "users": [{"id": 1}, {"id": 2}],
                        "type": {"id": "file"},
                    }
                ],
            )
        if path.endswith("/results/7/download"):
            return httpx.Response(200, json={"bundle_info": {"id": 88}})
        if path.endswith("/remove"):
            return httpx.Response(204)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    assert await client.ready()
    assert await client.bundles() == [{"id": 8}]
    results = await client.search(["Movie"], extensions=(".mkv",))
    assert len(results) == 1
    assert results[0].release_id == "17d8237ade22d05e21505732053a860b4ab71de7"
    assert results[0].published_at == 1_403_129_739
    assert results[0].availability == 4
    release = SearchResult(release_id="a" * 40, name="Movie.mkv", size=100, tth="TTH")
    assert await client.download(release) == "88"
    await client.remove_bundle("88")
    assert ("DELETE", "/api/v1/search/42") in calls
    await http.aclose()


async def test_upstream_failures_are_explicit():
    def handler(request: httpx.Request):
        raise httpx.ConnectError("offline", request=request)

    client, http = make_client(handler)
    assert not await client.ready()
    with pytest.raises(AirDCError):
        await client.bundles()
    with pytest.raises(AirDCError):
        await client.search(["Movie"])
    with pytest.raises(AirDCError):
        await client.remove_bundle("88")
    await http.aclose()


async def test_season_search_prioritizes_directories():
    hub_queries = []

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 42})
        if path.endswith("/hub_search"):
            hub_queries.append(request.read())
            return httpx.Response(204)
        if "/results/0/" in path:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "name": "Show Temporada 01",
                        "path": "/Show/Temporada 01/",
                        "size": 200,
                        "type": {"id": "directory", "files": 2},
                    }
                ],
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    results = await client.search(["Show"], season=1)

    assert [result.name for result in results] == ["Show Temporada 01"]
    assert len(hub_queries) == 1
    assert b'"file_type":"directory"' in hub_queries[0]
    await http.aclose()


async def test_season_search_falls_back_to_all_result_types():
    hub_queries = []

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 42})
        if path.endswith("/hub_search"):
            hub_queries.append(request.read())
            return httpx.Response(204)
        if "/results/0/" in path:
            if len(hub_queries) == 1:
                return httpx.Response(200, json=[])
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 8,
                        "name": "Show S01",
                        "path": "/Show/S01/",
                        "size": 200,
                        "type": {"id": "directory", "files": 2},
                    }
                ],
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    results = await client.search(["Show"], season=1)

    assert [result.name for result in results] == ["Show S01"]
    assert len(hub_queries) == 2
    assert b'"file_type":"directory"' in hub_queries[0]
    assert b'"file_type"' not in hub_queries[1]
    await http.aclose()


async def test_season_search_skips_fallback_when_directory_candidates_already_inspected():
    hub_queries = []

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 43})
        if path.endswith("/hub_search"):
            hub_queries.append(request.read())
            return httpx.Response(204)
        if "/results/0/" in path:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 9,
                        "name": "Show (2020)",
                        "path": "/Show (2020)/",
                        "size": 500 * 1024 * 1024,
                        "type": {"id": "directory", "files": 5},
                        "users": {"user": {"cid": "CID-1", "hub_url": "adc://hub"}},
                    }
                ],
            )
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            return httpx.Response(200, json={"id": "CID-1"})
        if path == "/api/v1/filelists/CID-1" and request.method == "GET":
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": {"path": "/Show (2020)/"}})
        if path == "/api/v1/filelists/CID-1/items/0/1000":
            return httpx.Response(
                200,
                json={
                    "list_path": "/Show (2020)/",
                    "items": [{"name": "Season 01", "path": "/Show (2020)/Season 01/", "type": {"id": "directory"}}],
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    results = await client.search(["Show"], season=6)
    assert results == []
    assert len(hub_queries) == 1
    await http.aclose()


def test_result_filters_seasons_extensions_and_invalid_items():
    client, _ = make_client(lambda request: httpx.Response(200))
    raw = [
        {"id": 1, "name": "Show Temporada 01", "size": 200, "type": {"id": "directory"}},
        {"id": 2, "name": "Show Temporada 02", "size": 200, "type": {"id": "directory"}},
        {"id": 3, "name": "tiny.mkv", "size": 0, "tth": "BAD"},
    ]
    results = client._convert_results(raw, "Show", 1, (".mkv",))
    assert [r.name for r in results] == ["Show Temporada 01"]
    assert results[0].tth is None


def test_convert_results_deduplicates_same_source_cid_and_path():
    client, _ = make_client(lambda request: httpx.Response(200))
    path = "/phobos/Series/La Ruta (2022)/La.Ruta.S01.1080p.WEB-DL/"
    users = {"count": 1, "user": {"cid": "CID-PHOBOS", "hub_url": "adc://hub"}}
    raw = [
        {
            "id": 10,
            "name": "La.Ruta.S01.1080p.WEB-DL",
            "path": path,
            "size": 10 * 1024**3,
            "type": {"id": "directory", "files": 8},
            "users": users,
        },
        {
            "id": f"filelist:CID-PHOBOS:{path}",
            "name": "La.Ruta.S01.1080p.WEB-DL",
            "path": path,
            "size": 10 * 1024**3,
            "type": {"id": "bundle", "files": 8},
            "users": users,
            "_verified_display": "La Ruta (2022) S01 1080p WEB DL SPANISH",
            "_download_via_filelist": True,
        },
    ]
    results = client._convert_results(raw, "La Ruta", 1, (".mkv",))
    assert len(results) == 1
    assert results[0].download_via_filelist is True
    assert results[0].name == "La Ruta (2022) S01 1080p WEB DL SPANISH"


async def test_download_falls_back_to_other_user_with_same_tth_and_checks_hub_search_errors():
    hub_payloads = []
    download_payloads = []

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 15})
        if path.endswith("/hub_search"):
            hub_payloads.append(request.read())
            return httpx.Response(204)
        if "/results/0/" in path:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 99,
                        "name": "Movie.OtherCopy.mkv",
                        "path": "/Other/Movie.OtherCopy.mkv",
                        "size": 100,
                        "tth": "TTH-EXACT",
                        "type": {"id": "file"},
                        "users": {"user": {"cid": "CID-OTHER"}},
                    }
                ],
            )
        if path.endswith("/results/99/download"):
            download_payloads.append(request.read())
            return httpx.Response(200, json={"bundle_info": {"id": 321}})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    release = SearchResult(
        release_id="a" * 40,
        name="Movie.mkv",
        size=100,
        tth="TTH-EXACT",
        source_cid="CID-OFFLINE",
        source_path="/Offline/Movie.mkv",
    )
    assert await client.download(release) == "321"
    assert b'"file_type":"tth"' in hub_payloads[0]
    assert b'"pattern":"TTH-EXACT"' in hub_payloads[0]
    assert b'"target_directory":"/downloads/"' in download_payloads[0]
    assert b'"target_name":"Movie.mkv"' in download_payloads[0]
    await http.aclose()

    assert AirDCClient._safe_target_name("Fate/Stay Night: S01?") == "Fate Stay Night S01"
    assert (
        AirDCClient._common_technical_suffix(
            ["01x01 Piloto.mkv", "01x02 Episodio.mkv"],
            fallback_name="Temporada 1 [4K WEB-DL x265 Dual]",
        )
        == "2160p WEB-DL x265 SPANISH"
    )
    assert AirDCClient._common_technical_suffix(["Show.S01E01.1080i.HDTV.mkv", "Show.S01E02.1080i.HDTV.mkv"]) == (
        "1080i HDTV"
    )

    def fail_hub(request: httpx.Request):
        if request.url.path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 16})
        if request.url.path.endswith("/hub_search"):
            return httpx.Response(500)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    failing_client, failing_http = make_client(fail_hub)
    with pytest.raises(AirDCError):
        await failing_client.download(release)
    await failing_http.aclose()


async def test_wait_filelist_fails_fast_on_download_failed():
    polls = 0

    def handler(request: httpx.Request):
        nonlocal polls
        polls += 1
        return httpx.Response(200, json={"state": {"id": "download_failed"}})

    client, http = make_client(handler)
    assert await client._wait_filelist("CID-DEAD") is False
    assert polls == 1
    await http.aclose()


def test_generic_folder_is_verified_from_descendant_episodes():
    client, _ = make_client(lambda request: httpx.Response(200))
    cid = "CID"
    parent = {
        "id": "parent",
        "name": "La casa de los espíritus (2026)",
        "path": "/Series/La casa de los espíritus (2026)/",
        "size": 800,
        "type": {"id": "directory", "directories": 1, "files": 8},
        "users": {"count": 1, "user": {"cid": cid, "hub_url": "adc://hub"}},
    }
    children = [
        {
            "id": f"episode-{episode}",
            "name": f"La casa de los espíritus.S01E{episode:02d}.1080p.WEB-DL.ESP.mkv",
            "path": f"{parent['path']}S01/episode-{episode}.mkv",
            "size": 100,
            "type": {"id": "file"},
            "users": parent["users"],
        }
        for episode in range(1, 9)
    ]

    results = client._convert_results([parent, *children], "La casa de los espíritus", 1, (".mkv",))

    assert len(results) == 1
    assert results[0].name == "La casa de los espíritus (2026) S01 1080p WEB-DL SPANISH"
    assert results[0].source_name == parent["name"]
    assert results[0].source_path == parent["path"]


def test_generic_multiseason_or_incomplete_folder_is_not_a_pack():
    client, _ = make_client(lambda request: httpx.Response(200))
    parent = {
        "id": "parent",
        "name": "Show",
        "path": "/Show/",
        "size": 300,
        "type": {"id": "directory", "files": 3},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }
    children = [
        {
            "id": str(episode),
            "name": name,
            "path": f"/Show/{name}",
            "size": 100,
            "type": {"id": "file"},
            "users": parent["users"],
        }
        for episode, name in enumerate(("Show.S01E01.mkv", "Show.S01E03.mkv", "Show.S02E01.mkv"), 1)
    ]

    assert client._convert_results([parent, *children], "Show", 1, (".mkv",)) == []


async def test_partial_filelist_recognizes_and_downloads_nested_season():
    calls = []
    directory_download_payloads = []
    location = {"path": "/Show/", "name": "Show"}

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            return httpx.Response(200, json={"id": "CID"})
        if path == "/api/v1/filelists/CID" and request.method == "GET":
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": location})
        if path == "/api/v1/filelists/CID/directory":
            location["path"] = "/Show/S01/"
            return httpx.Response(204)
        if path == "/api/v1/filelists/CID/items/0/1000":
            if location["path"] == "/Show/":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": 2,
                                "name": "S01",
                                "path": "/Show/S01/",
                                "size": 200,
                                "type": {"id": "directory", "files": 2},
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": episode,
                            "name": f"S01E{episode:02d}.1080p.mkv",
                            "path": f"/Show/S01/S01E{episode:02d}.1080p.mkv",
                            "size": 100,
                            "type": {"id": "file"},
                        }
                        for episode in (1, 2)
                    ]
                },
            )
        if path == "/api/v1/filelists/CID" and request.method == "DELETE":
            return httpx.Response(204)
        if path == "/api/v1/filelists/directory_downloads" and request.method == "POST":
            directory_download_payloads.append(request.read())
            return httpx.Response(200, json={"id": 55})
        if path == "/api/v1/filelists/directory_downloads/55":
            return httpx.Response(200, json={"state": "finished", "queue_info": {"bundle": {"id": 88}}})
        return httpx.Response(404)

    client, http = make_client(handler)
    folder = {
        "id": "parent",
        "name": "Show",
        "path": "/Show/",
        "size": 200,
        "type": {"id": "directory", "directories": 1, "files": 2},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }
    inspected = await client._inspect_partial_filelist(folder, "Show", 1)
    assert inspected is not None
    results = client._convert_results([inspected], "Show", 1, (".mkv",))
    assert results[0].name == "Show S01 1080p"
    assert results[0].source_path == "/Show/S01/"
    assert results[0].download_via_filelist
    assert await client.download(results[0]) == "88"
    assert b'"target_name":"Show S01 1080p"' in directory_download_payloads[0]
    assert b'"target_directory":"/downloads/"' in directory_download_payloads[0]
    assert ("DELETE", "/api/v1/filelists/CID") in calls
    await http.aclose()


async def test_partial_filelist_selects_only_requested_season_from_mixed_root():
    calls = []

    def video(season: int, episode: int) -> dict:
        return {
            "id": f"{season}-{episode}",
            "name": f"Show.S{season:02d}E{episode:02d}.1080p.DUAL.mkv",
            "path": f"/Show/Show.S{season:02d}E{episode:02d}.1080p.DUAL.mkv",
            "size": 100 + episode,
            "tth": f"TTH-{season}-{episode}",
            "type": {"id": "file"},
        }

    items = [*(video(1, episode) for episode in range(1, 7)), *(video(2, episode) for episode in range(1, 4))]

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path, request.content))
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            return httpx.Response(200, json={"id": "CID"})
        if path == "/api/v1/filelists/CID" and request.method == "GET":
            return httpx.Response(
                200,
                json={"state": {"id": "loaded"}, "location": {"path": "/Show/", "name": "Show"}},
            )
        if path == "/api/v1/filelists/CID/items/0/1000":
            return httpx.Response(200, json={"items": items})
        if path == "/api/v1/filelists/CID" and request.method == "DELETE":
            return httpx.Response(204)
        if path == "/api/v1/queue/bundles/directory" and request.method == "POST":
            return httpx.Response(200, json={"files_queued": 3, "bundle": {"id": 99}})
        return httpx.Response(404)

    client, http = make_client(handler)
    folder = {
        "id": "parent",
        "name": "Show",
        "path": "/Show/",
        "size": sum(value["size"] for value in items),
        "type": {"id": "directory", "files": len(items)},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }

    inspected = await client._inspect_partial_filelist(folder, "Show", 2)
    assert inspected is not None
    assert inspected["size"] == sum(100 + episode for episode in range(1, 4))
    results = client._convert_results([inspected], "Show", 2, (".mkv",))
    assert len(results) == 1
    release = results[0]
    assert release.name == "Show S02 1080p SPANISH"
    assert [value["name"] for value in release.selected_files] == [
        f"Show.S02E{episode:02d}.1080p.DUAL.mkv" for episode in range(1, 4)
    ]
    assert not release.download_via_filelist
    assert await client.download(release) == "99"
    payload = next(
        content for method, path, content in calls if method == "POST" and path == "/api/v1/queue/bundles/directory"
    )
    assert b"S01" not in payload
    assert payload.count(b"S02E") == 3
    assert b'"target_name":"Show S02 1080p SPANISH"' in payload
    assert b'"target_directory":"/downloads/"' in payload
    await http.aclose()


async def test_mixed_root_rejects_duplicate_or_gapped_requested_season():
    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            return httpx.Response(200, json={"id": "CID"})
        if path == "/api/v1/filelists/CID" and request.method == "GET":
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": {"path": "/Show/"}})
        if path == "/api/v1/filelists/CID/items/0/1000":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "name": name,
                            "path": f"/Show/{name}",
                            "size": 100,
                            "tth": f"TTH-{index}",
                            "type": {"id": "file"},
                        }
                        for index, name in enumerate(
                            ("Show.S01E01.mkv", "Show.S03E01.mkv", "Show.S03E03.mkv"), 1
                        )
                    ]
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    folder = {
        "name": "Show",
        "path": "/Show/",
        "size": 300,
        "type": {"id": "directory", "files": 3},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }
    assert await client._inspect_partial_filelist(folder, "Show", 3) is None
    await http.aclose()


async def test_partial_filelist_reuses_existing_list_at_same_mixed_root():
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[{"id": "CID", "location": {"path": "/Show/"}}])
        if request.url.path == "/api/v1/filelists/CID" and request.method == "GET":
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": {"path": "/Show/"}})
        if request.url.path == "/api/v1/filelists/CID/items/0/1000":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "name": f"Show.S{season:02d}E{episode:02d}.mkv",
                            "path": f"/Show/Show.S{season:02d}E{episode:02d}.mkv",
                            "size": 100,
                            "tth": f"TTH-{season}-{episode}",
                            "type": {"id": "file"},
                        }
                        for season, episode in ((1, 1), (2, 1), (2, 2))
                    ]
                },
            )
        return httpx.Response(404)

    client, http = make_client(handler)
    folder = {
        "name": "Show",
        "path": "/Show/",
        "size": 300,
        "type": {"id": "directory", "files": 3},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }
    inspected = await client._inspect_partial_filelist(folder, "Show", 2)
    assert inspected is not None
    assert len(inspected["_selected_files"]) == 2
    assert ("POST", "/api/v1/filelists") not in calls
    assert ("DELETE", "/api/v1/filelists/CID") not in calls
    await http.aclose()


async def test_open_filelist_location_moves_existing_session():
    requests = []
    location = {"path": "/Elsewhere/"}

    def handler(request: httpx.Request):
        requests.append((request.method, request.url.path, request.content))
        if request.url.path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[{"id": "CID"}])
        if request.url.path == "/api/v1/filelists/CID/directory":
            location["path"] = "/Series/Show/S01/"
            return httpx.Response(204)
        if request.url.path == "/api/v1/filelists/CID":
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": location})
        return httpx.Response(404)

    client, http = make_client(handler)
    client.settings.airdcpp_web_url = "https://airdc.example"
    release = SearchResult(
        release_id="b" * 40,
        name="Show S01",
        size=100,
        item_type="directory",
        source_cid="CID",
        source_hub_url="adc://hub",
        source_path="/Series/Show/S01/",
    )

    assert await client.open_filelist_location(release) == "https://airdc.example/filelists/session/CID"
    assert ("POST", "/api/v1/filelists/CID/directory", b'{"list_path":"/Series/Show/S01/"}') in requests
    await http.aclose()


async def test_partial_filelist_moves_existing_session_and_restores_original_path():
    calls = []
    location = {"path": "/What/I/Was/Browsing/"}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[{"id": "CID"}])
        if path == "/api/v1/filelists/CID" and request.method == "GET":
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": location})
        if path == "/api/v1/filelists/CID/directory":
            requested = request.content.decode().split('"list_path":"', 1)[1].split('"', 1)[0]
            calls.append(requested)
            location["path"] = requested
            return httpx.Response(204)
        if path == "/api/v1/filelists/CID/items/0/1000":
            if location["path"] == "/Series/Show/":
                return httpx.Response(
                    200,
                    json={
                        "list_path": location["path"],
                        "items": [
                            {
                                "name": "Temporada 03",
                                "path": "/Series/Show/Temporada 03/",
                                "size": 200,
                                "type": {"id": "directory", "files": 2},
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "list_path": location["path"],
                    "items": [
                        {
                            "name": f"Show.S03E{episode:02d}.1080p.mkv",
                            "size": 100,
                            "type": {"id": "file"},
                        }
                        for episode in (1, 2)
                    ],
                },
            )
        return httpx.Response(404)

    client, http = make_client(handler)
    folder = {
        "name": "Show",
        "path": "/Series/Show/",
        "size": 200,
        "type": {"id": "directory", "files": 2},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }

    inspected = await client._inspect_partial_filelist(folder, "Show", 3)

    assert inspected is not None
    assert inspected["_verified_display"] == "Show S03 1080p"
    assert calls == [
        "/Series/Show/",
        "/Series/Show/Temporada 03/",
        "/What/I/Was/Browsing/",
    ]
    assert location["path"] == "/What/I/Was/Browsing/"
    await http.aclose()


async def test_filelist_lock_serializes_same_cid_and_allows_different_cids():
    client, http = make_client(lambda _: httpx.Response(404))
    active_same_cid = 0
    max_same_cid = 0
    different_cid_entered = asyncio.Event()

    async def same_cid_worker():
        nonlocal active_same_cid, max_same_cid
        async with client._filelist_lock("CID"):
            active_same_cid += 1
            max_same_cid = max(max_same_cid, active_same_cid)
            await asyncio.sleep(0.02)
            active_same_cid -= 1

    async def different_cid_worker():
        async with client._filelist_lock("OTHER"):
            different_cid_entered.set()
            await asyncio.sleep(0.01)

    first = asyncio.create_task(same_cid_worker())
    second = asyncio.create_task(same_cid_worker())
    other = asyncio.create_task(different_cid_worker())
    await asyncio.wait_for(different_cid_entered.wait(), timeout=0.1)
    await asyncio.gather(first, second, other)

    assert max_same_cid == 1
    assert client._filelist_locks == {}
    await http.aclose()


async def test_download_without_tth_uses_custom_save_path_and_no_tth_file_type():
    hub_payloads = []
    download_payloads = []

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 21})
        if path.endswith("/hub_search"):
            hub_payloads.append(request.read())
            return httpx.Response(204)
        if "/results/0/" in path:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 5,
                        "name": "Show S01",
                        "path": "/Series/Show S01/",
                        "size": 500,
                        "type": {"id": "directory"},
                        "users": {"user": {"cid": "CID-1"}},
                    }
                ],
            )
        if path.endswith("/results/5/download"):
            download_payloads.append(request.read())
            return httpx.Response(200, json={"bundle_info": {"id": 501}})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    settings = Settings(
        testing=True,
        airdcpp_url="http://airdcpp",
        airdcpp_user="user",
        airdcpp_pass=SecretStr("pass"),
        save_path="/downloads/radarr",
        search_poll_interval=0.1,
        search_timeout=2,
        download_search_timeout=15,
        search_stable_cycles=1,
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AirDCClient(http, settings)
    release = SearchResult(
        release_id="b" * 40,
        name="Show S01",
        size=500,
        item_type="directory",
        source_name="Show S01",
        source_cid="CID-1",
        source_path="/Series/Show S01/",
    )
    assert await client.download(release) == "501"
    assert b'"file_type"' not in hub_payloads[0]
    assert b'"target_directory":"/downloads/radarr/"' in download_payloads[0]
    await http.aclose()


async def test_season_validation_ignores_episode_zero_specials():
    location = {"path": "/Mr Robot/"}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            return httpx.Response(200, json={"id": "CID"})
        if path == "/api/v1/filelists/CID" and request.method == "GET":
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": location})
        if path == "/api/v1/filelists/CID/directory":
            location["path"] = "/Mr Robot/T.2 [1080p-dual]/"
            return httpx.Response(204)
        if path == "/api/v1/filelists/CID/items/0/1000":
            if location["path"] == "/Mr Robot/":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": 2,
                                "name": "T.2 [1080p-dual]",
                                "path": "/Mr Robot/T.2 [1080p-dual]/",
                                "size": 300,
                                "type": {"id": "directory", "files": 3},
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": episode,
                            "name": f"MR Robot.[Cap.2x{episode:02d}].mkv",
                            "path": f"/Mr Robot/T.2 [1080p-dual]/MR Robot.[Cap.2x{episode:02d}].mkv",
                            "size": 100,
                            "type": {"id": "file"},
                        }
                        for episode in (0, 1, 2)
                    ]
                },
            )
        if path == "/api/v1/filelists/CID" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    folder = {
        "id": "parent",
        "name": "Mr. Robot (2015)",
        "path": "/Mr Robot/",
        "size": 300,
        "type": {"id": "directory", "directories": 1, "files": 3},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }
    inspected = await client._inspect_partial_filelist(folder, "Mr. Robot", 2)
    assert inspected is not None
    assert inspected["_verified_display"] == "Mr. Robot (2015) S02 1080p SPANISH"
    assert inspected["size"] == 300
    assert inspected["type"] == {"id": "bundle", "files": 3}

    # También debe aceptar episodio 0 en _verified_season_folders.
    parent = {
        "id": "parent",
        "name": "Mr. Robot (2015)",
        "path": "/Mr Robot/",
        "size": 300,
        "type": {"id": "directory", "files": 3},
        "users": {"user": {"cid": "CID", "hub_url": "adc://hub"}},
    }
    children = [
        {
            "id": f"ep-{episode}",
            "name": f"Mr.Robot.S02E{episode:02d}.1080p.mkv",
            "path": f"/Mr Robot/S02/ep-{episode}.mkv",
            "size": 100,
            "type": {"id": "file"},
            "users": parent["users"],
        }
        for episode in (0, 1, 2)
    ]
    verified = client._verified_season_folders([parent, *children], 2)
    assert verified == {"parent": "Mr. Robot (2015) S02 1080p"}
    await http.aclose()


async def test_hub_search_waits_for_queue_time_and_sets_video_filter():
    hub_payloads = []
    polls = 0

    def handler(request: httpx.Request):
        nonlocal polls
        path = request.url.path
        if path == "/api/v1/search" and request.method == "POST":
            return httpx.Response(200, json={"id": 60})
        if path.endswith("/hub_search"):
            hub_payloads.append(request.read())
            return httpx.Response(200, json={"queue_time": 50, "queued_count": 1, "search_id": "1"})
        if "/results/0/" in path:
            polls += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "Movie.2024.1080p.mkv",
                        "size": 100 * 1024 * 1024,
                        "tth": "TTH-Q",
                        "hits": 1,
                        "users": {"count": 1, "user": {"cid": "C1", "hub_url": "adc://hub"}},
                        "type": {"id": "file"},
                    }
                ],
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    results = await client.search(["Movie 2024"], extensions=(".mkv",))
    assert len(results) == 1
    assert results[0].availability == 1
    assert b'"file_type":"video"' in hub_payloads[0]
    assert b'"min_size":52428800' in hub_payloads[0]
    assert polls >= 1
    await http.aclose()


async def test_season_inspection_skips_other_seasons_non_tv_paths_and_uses_folder_fallback():
    opened_paths: list[str] = []

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            body = request.content.decode()
            opened_paths.append(body)
            return httpx.Response(200, json={"id": "CID-OK"})
        if path == "/api/v1/filelists/CID-OK" and request.method == "GET":
            return httpx.Response(
                200,
                json={"state": {"id": "loaded"}, "location": {"path": "/Series/Chernobyl (2019) [4K DV]/"}},
            )
        if path == "/api/v1/filelists/CID-OK/items/0/1000":
            return httpx.Response(
                200,
                json={
                    "list_path": "/Series/Chernobyl (2019) [4K DV]/",
                    "items": [
                        {
                            "name": f"Chernobyl.S01E0{n}.H.265.DD+5.1.mkv",
                            "size": 500 * 1024 * 1024,
                            "type": {"id": "file"},
                        }
                        for n in (1, 2)
                    ],
                },
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)
    raw = [
        {
            "id": 1,
            "name": "Chernobyl S03",
            "path": "/Series/Chernobyl S03/",
            "size": 5 * 1024**3,
            "type": {"id": "directory", "files": 5},
            "users": {"user": {"cid": "CID-S3", "hub_url": "adc://hub"}},
        },
        {
            "id": 2,
            "name": "Chernobyl",
            "path": "/Juegos PC/Chernobyl/",
            "size": 50 * 1024**3,
            "type": {"id": "directory", "files": 10},
            "users": {"user": {"cid": "CID-GAME", "hub_url": "adc://hub"}},
        },
        {
            "id": 3,
            "name": "Chernobyl (2019) [4K DV]",
            "path": "/Series/Chernobyl (2019) [4K DV]/",
            "size": 10 * 1024**3,
            "type": {"id": "directory", "files": 5, "directories": 0},
            "users": {"user": {"cid": "CID-OK", "hub_url": "adc://hub"}},
        },
    ]
    enriched = await client._inspect_ambiguous_season_folders(raw, "Chernobyl", 1)
    assert len(opened_paths) == 1
    assert "CID-OK" in opened_paths[0]
    inspected = [item for item in enriched if item.get("_verified_display")]
    assert len(inspected) == 1
    assert inspected[0]["_verified_display"] == "Chernobyl (2019) [4K DV] S01 2160p DDP 5.1 H.265"
    await http.aclose()


async def test_messy_tv_folders_mixed_explicit_nested_quality_multiep_and_numbered():
    # 1. Carpeta explícita mentirosa ("T6" con S06 + S07 mezcladas) -> reemplazada por bundle selectivo S06.
    # 2. Carpeta "T11" con archivos .ts y subcarpeta "Temporada 12" -> bundle selectivo S11 sin T12.
    # 3. Carpeta "Season 2 - Dragon Ball Z" con 291 archivos 001..291 -> suprimida (inválida).
    # 4. Pack multitemporada "[Las 5 Temp.]" -> inspeccionado para S05 con nombre limpio.
    # 5. Carpeta anidada 2 niveles ("Temporada 11/1080p/") y ficheros solo numerados ("01 - ...").
    locations: dict[str, str] = {}

    def handler(request: httpx.Request):
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            body = request.read().decode()
            import json

            payload = json.loads(body)
            cid = payload["user"]["cid"]
            locations[cid] = payload["directory"]
            return httpx.Response(200, json={"id": cid})
        if path.startswith("/api/v1/filelists/") and path.endswith("/directory"):
            cid = path.split("/")[4]
            import json

            locations[cid] = json.loads(request.read().decode())["list_path"]
            return httpx.Response(204)
        if path.startswith("/api/v1/filelists/") and "/items/" in path:
            cid = path.split("/")[4]
            loc = locations[cid]
            if cid == "CID-T6":
                return httpx.Response(
                    200,
                    json={
                        "list_path": loc,
                        "items": [
                            {
                                "name": f"TWD {s}x0{e}.mkv",
                                "size": 500,
                                "tth": f"TTH-{s}-{e}",
                                "type": {"id": "file"},
                            }
                            for s in (6, 7)
                            for e in (1, 2)
                        ],
                    },
                )
            if cid == "CID-T11":
                return httpx.Response(
                    200,
                    json={
                        "list_path": loc,
                        "items": [
                            {"name": "LQSA 11x01.ts", "size": 500, "tth": "TS1", "type": {"id": "file"}},
                            {"name": "LQSA 11x02.ts", "size": 500, "tth": "TS2", "type": {"id": "file"}},
                            {
                                "name": "Temporada 12",
                                "path": "/LQSA T11/Temporada 12/",
                                "size": 9000,
                                "type": {"id": "directory", "files": 16},
                            },
                        ],
                    },
                )
            if cid == "CID-DBZ":
                return httpx.Response(
                    200,
                    json={
                        "list_path": loc,
                        "items": [
                            {"name": f"Dragon Ball Z {n:03d}.mkv", "size": 200, "tth": f"D{n}", "type": {"id": "file"}}
                            for n in range(1, 30)
                        ],
                    },
                )
            if cid == "CID-NESTED":
                if loc == "/Show/":
                    return httpx.Response(
                        200,
                        json={
                            "list_path": loc,
                            "items": [
                                {
                                    "name": "Temporada 11",
                                    "path": "/Show/Temporada 11/",
                                    "size": 1000,
                                    "type": {"id": "directory", "files": 0, "directories": 1},
                                }
                            ],
                        },
                    )
                if loc == "/Show/Temporada 11/":
                    return httpx.Response(
                        200,
                        json={
                            "list_path": loc,
                            "items": [
                                {
                                    "name": "1080p",
                                    "path": "/Show/Temporada 11/1080p/",
                                    "size": 1000,
                                    "type": {"id": "directory", "files": 3, "directories": 0},
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "list_path": loc,
                        "items": [
                            {"name": "01 - Piloto.mkv", "size": 300, "tth": "N1", "type": {"id": "file"}},
                            {"name": "02 - Segundo.mkv", "size": 300, "tth": "N2", "type": {"id": "file"}},
                            {"name": "03 - Tercero.mkv", "size": 300, "tth": "N3", "type": {"id": "file"}},
                        ],
                    },
                )
        if path.startswith("/api/v1/filelists/") and request.method == "GET":
            cid = path.split("/")[4]
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": {"path": locations[cid]}})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)

    # Caso T6 mezclado S06 + S07
    raw_t6 = [
        {
            "id": 1,
            "name": "The walking dead (2010) T6 [Bdrip 1080p]",
            "path": "/TWD T6/",
            "size": 211 * 1024**3,
            "type": {"id": "directory", "files": 32, "directories": 0},
            "users": {"count": 1, "user": {"cid": "CID-T6", "hub_url": "adc://hub"}},
        }
    ]
    res_t6 = client._convert_results(
        await client._inspect_ambiguous_season_folders(raw_t6, "The Walking Dead", 6), "The Walking Dead", 6, ()
    )
    assert len(res_t6) == 1
    assert res_t6[0].size == 1000
    assert [f["name"] for f in res_t6[0].selected_files] == ["TWD 6x01.mkv", "TWD 6x02.mkv"]

    # Caso T11 con .ts y subcarpeta Temporada 12
    raw_t11 = [
        {
            "id": 2,
            "name": "La que se avecina T11",
            "path": "/LQSA T11/",
            "size": 152 * 1024**3,
            "type": {"id": "directory", "files": 29, "directories": 1},
            "users": {"count": 1, "user": {"cid": "CID-T11", "hub_url": "adc://hub"}},
        }
    ]
    res_t11 = client._convert_results(
        await client._inspect_ambiguous_season_folders(raw_t11, "La que se avecina", 11), "La que se avecina", 11, ()
    )
    assert len(res_t11) == 1
    assert [f["name"] for f in res_t11[0].selected_files] == ["LQSA 11x01.ts", "LQSA 11x02.ts"]

    # Caso Season 2 mentiroso con 291 archivos sin S02
    raw_dbz = [
        {
            "id": 3,
            "name": "Season 2 - Dragon Ball Z",
            "path": "/Season 2 - DBZ/",
            "size": 69 * 1024**3,
            "type": {"id": "directory", "files": 291, "directories": 0},
            "users": {"count": 1, "user": {"cid": "CID-DBZ", "hub_url": "adc://hub"}},
        }
    ]
    res_dbz = client._convert_results(
        await client._inspect_ambiguous_season_folders(raw_dbz, "Dragon Ball Z", 2), "Dragon Ball Z", 2, ()
    )
    assert res_dbz == []

    # Caso carpeta anidada 2 niveles Temporada 11/1080p/ + ficheros solo numerados
    raw_nested = [
        {
            "id": 4,
            "name": "Show (2007)",
            "path": "/Show/",
            "size": 500 * 1024**3,
            "type": {"id": "directory", "files": 200, "directories": 15},
            "users": {"count": 1, "user": {"cid": "CID-NESTED", "hub_url": "adc://hub"}},
        }
    ]
    res_nested = client._convert_results(
        await client._inspect_ambiguous_season_folders(raw_nested, "Show", 11), "Show", 11, ()
    )
    assert len(res_nested) == 1
    assert res_nested[0].source_path == "/Show/Temporada 11/1080p/"
    assert "1080p" in res_nested[0].name

    # Caso episodios combinados (10X17x18) + 1 extra sin numerar + especiales S00 en carpeta explícita
    validated = client._validate_season_videos(
        [
            {"name": "Friends 10x01.mkv", "size": 500, "tth": "A"},
            {"name": "Friends 10x02x03.mkv", "size": 500, "tth": "B"},
            {"name": "Friends 10x04.mkv", "size": 500, "tth": "C"},
            {"name": "Friends S00EP01 Especial.mkv", "size": 100, "tth": "D"},
            {"name": "Friends - Extra Movie.mkv", "size": 400, "tth": "E"},
        ],
        season=10,
        explicit_target=True,
    )
    assert validated is not None
    assert len(validated[1]) == 3

    # Resolución explícita 1080p prevalece sobre "Master 4K" (caso Dark)
    suffix = client._common_technical_suffix(
        [],
        "Dark (2017) T1 [Master 4K-WEBRip 1080p x264 Dual AC3 5.1 Subs][GrupoHDS]",
    )
    assert "1080p" in suffix and "2160p" not in suffix

    # Season 0 (Specials) permite episodios no contiguos (S00E01, S00E05)
    specials = client._validate_season_videos(
        [
            {"name": "Breaking Bad S00E01.mkv", "size": 200, "tth": "SP1"},
            {"name": "Breaking Bad S00E05.mkv", "size": 200, "tth": "SP5"},
        ],
        season=0,
        explicit_target=True,
    )
    assert specials is not None
    assert len(specials[0]) == 2
    await http.aclose()


async def test_issue19_zero_size_and_subfolder_only_series_folders():
    """Issue #19: carpetas raíz con size=0 y sin archivos directos (solo subcarpetas) o sin DU."""
    locations: dict[str, str] = {}
    inspected_cids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            payload = json.loads(request.content.decode())
            cid = payload["user"]["cid"]
            locations[cid] = payload["directory"]
            inspected_cids.append(cid)
            return httpx.Response(200, json={"id": cid})
        if path.startswith("/api/v1/filelists/") and path.endswith("/directory") and request.method == "POST":
            cid = path.split("/")[4]
            locations[cid] = json.loads(request.content.decode())["list_path"]
            return httpx.Response(204)
        if path.startswith("/api/v1/filelists/") and "/items/" in path:
            cid = path.split("/")[4]
            loc = locations[cid]
            if cid in {"CID-ZERO-SUBDIRS", "CID-ZERO-NODU", "CID-KNOWN-SIZE"}:
                if loc == "/Series/Cazadores de sombras {tvdb-295837}/":
                    return httpx.Response(
                        200,
                        json={
                            "list_path": loc,
                            "items": [
                                {
                                    "name": "Temporada 1",
                                    "path": f"{loc}Temporada 1/",
                                    "size": 0,
                                    "type": {"id": "directory", "files": 13, "directories": 0},
                                },
                                {
                                    "name": "Temporada 2",
                                    "path": f"{loc}Temporada 2/",
                                    "size": 0,
                                    "type": {"id": "directory", "files": 20, "directories": 0},
                                },
                                {
                                    "name": "Temporada 3",
                                    "path": f"{loc}Temporada 3/",
                                    "size": 0,
                                    "type": {"id": "directory", "files": 22, "directories": 0},
                                },
                            ],
                        },
                    )
                if loc.endswith("/Temporada 2/"):
                    return httpx.Response(
                        200,
                        json={
                            "list_path": loc,
                            "items": [
                                {
                                    "name": "Cazadores de sombras 2x01 [1080p WEB-DL Dual].mkv",
                                    "size": 1500 * 1024**2,
                                    "tth": "SH1",
                                    "type": {"id": "file"},
                                },
                                {
                                    "name": "Cazadores de sombras 2x02 [1080p WEB-DL Dual].mkv",
                                    "size": 1600 * 1024**2,
                                    "tth": "SH2",
                                    "type": {"id": "file"},
                                },
                            ],
                        },
                    )
            if cid == "CID-EXPLICIT-ZERO":
                return httpx.Response(
                    200,
                    json={
                        "list_path": loc,
                        "items": [
                            {
                                "name": "Cazadores de sombras S02E01 1080p.mkv",
                                "size": 1200 * 1024**2,
                                "tth": "EX1",
                                "type": {"id": "file"},
                            },
                            {
                                "name": "Cazadores de sombras S02E02 1080p.mkv",
                                "size": 1300 * 1024**2,
                                "tth": "EX2",
                                "type": {"id": "file"},
                            },
                        ],
                    },
                )
        if path.startswith("/api/v1/filelists/") and request.method == "GET":
            cid = path.split("/")[4]
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": {"path": locations[cid]}})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    client, http = make_client(handler)

    # Caso A: carpeta raíz con size=0, files=0, directories=3 (exactamente como Issue #19)
    raw_zero_subdirs = [
        {
            "id": 10,
            "name": "Cazadores de sombras {tvdb-295837}",
            "path": "/Series/Cazadores de sombras {tvdb-295837}/",
            "size": 0,
            "type": {"id": "directory", "files": 0, "directories": 3},
            "users": {"count": 1, "user": {"cid": "CID-ZERO-SUBDIRS", "hub_url": "adc://hub"}},
        }
    ]
    res_a = client._convert_results(
        await client._inspect_ambiguous_season_folders(raw_zero_subdirs, "Cazadores de sombras", 2),
        "Cazadores de sombras",
        2,
        (),
    )
    assert len(res_a) == 1
    assert res_a[0].source_path == "/Series/Cazadores de sombras {tvdb-295837}/Temporada 2/"
    assert res_a[0].size == 3100 * 1024**2
    assert "S02" in res_a[0].name and "1080p" in res_a[0].name

    # Caso B: peer DC++/NMDC sin extensión DU (size=0, files=0, directories=0)
    raw_zero_nodu = [
        {
            "id": 11,
            "name": "Cazadores de sombras {tvdb-295837}",
            "path": "/Series/Cazadores de sombras {tvdb-295837}/",
            "size": 0,
            "type": {"id": "directory", "files": 0, "directories": 0},
            "users": {"count": 1, "user": {"cid": "CID-ZERO-NODU", "hub_url": "adc://hub"}},
        }
    ]
    res_b = client._convert_results(
        await client._inspect_ambiguous_season_folders(raw_zero_nodu, "Cazadores de sombras", 2),
        "Cazadores de sombras",
        2,
        (),
    )
    assert len(res_b) == 1
    assert res_b[0].source_path == "/Series/Cazadores de sombras {tvdb-295837}/Temporada 2/"

    # Caso C: carpeta explícita de temporada con size=0 también se inspecciona para obtener tamaño real
    raw_explicit_zero = [
        {
            "id": 12,
            "name": "Cazadores de sombras S02",
            "path": "/Series/Cazadores de sombras S02/",
            "size": 0,
            "type": {"id": "directory", "files": 0, "directories": 0},
            "users": {"count": 1, "user": {"cid": "CID-EXPLICIT-ZERO", "hub_url": "adc://hub"}},
        }
    ]
    res_c = client._convert_results(
        await client._inspect_ambiguous_season_folders(raw_explicit_zero, "Cazadores de sombras", 2),
        "Cazadores de sombras",
        2,
        (),
    )
    assert len(res_c) == 1
    assert res_c[0].size == 2500 * 1024**2

    # Regresiones: carpeta pequeña conocida (25 MB) y carpeta con 1 archivo sin subcarpetas siguen descartándose
    inspected_cids.clear()
    raw_junk = [
        {
            "id": 13,
            "name": "Cazadores de sombras",
            "path": "/Series/Cazadores de sombras/",
            "size": 25 * 1024**2,
            "type": {"id": "directory", "files": 5, "directories": 0},
            "users": {"count": 1, "user": {"cid": "CID-SMALL", "hub_url": "adc://hub"}},
        },
        {
            "id": 14,
            "name": "Cazadores de sombras",
            "path": "/Series/Cazadores de sombras/",
            "size": 2 * 1024**3,
            "type": {"id": "directory", "files": 1, "directories": 0},
            "users": {"count": 1, "user": {"cid": "CID-SINGLE", "hub_url": "adc://hub"}},
        },
        {
            "id": 15,
            "name": "Cazadores de sombras",
            "path": "/Series/Cazadores de sombras/",
            "size": 0,
            "type": {"id": "directory", "files": 1, "directories": 0},
            "users": {"count": 1, "user": {"cid": "CID-SINGLE-ZERO", "hub_url": "adc://hub"}},
        },
    ]
    await client._inspect_ambiguous_season_folders(raw_junk, "Cazadores de sombras", 2)
    assert inspected_cids == []

    # Prioridad: con season_inspect_max=1, las carpetas con size > 0 tienen prioridad sobre size == 0
    client.settings.season_inspect_max = 1
    inspected_cids.clear()
    raw_prio = [
        {
            "id": 16,
            "name": "Cazadores de sombras {tvdb-295837}",
            "path": "/Series/Cazadores de sombras {tvdb-295837}/",
            "size": 0,
            "type": {"id": "directory", "files": 0, "directories": 3},
            "users": {"count": 1, "user": {"cid": "CID-ZERO-SUBDIRS", "hub_url": "adc://hub"}},
        },
        {
            "id": 17,
            "name": "Cazadores de sombras {tvdb-295837}",
            "path": "/Series/Cazadores de sombras {tvdb-295837}/",
            "size": 40 * 1024**3,
            "type": {"id": "directory", "files": 55, "directories": 3},
            "users": {"count": 1, "user": {"cid": "CID-KNOWN-SIZE", "hub_url": "adc://hub"}},
        },
    ]
    await client._inspect_ambiguous_season_folders(raw_prio, "Cazadores de sombras", 2)
    assert inspected_cids == ["CID-KNOWN-SIZE"]
    await http.aclose()
