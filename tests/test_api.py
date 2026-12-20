import asyncio

import httpx
import respx
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import DownloadRecord, SearchResult


def settings(tmp_path, **overrides):
    values = {
        "testing": True,
        "data_dir": tmp_path,
        "airdcpp_url": "http://airdcpp",
        "search_poll_interval": 0.1,
        "search_timeout": 2,
        "search_stable_cycles": 1,
    }
    values.update(overrides)
    return Settings(**values)


def test_health_caps_and_empty_search(tmp_path):
    app = create_app(settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/health/live").json()["status"] == "ok"
        caps = client.get("/torznab/api", params={"t": "caps"})
        assert caps.status_code == 200
        assert "<caps>" in caps.text
        result = client.get("/torznab/api", params={"t": "movie", "cat": "2000"})
        assert result.status_code == 200
        assert "Test Movie File" not in result.text
        assert "Resultado de validación" in result.text


def test_qbittorrent_login_and_upstream_failure(tmp_path):
    app = create_app(
        settings(
            tmp_path,
            testing=False,
            airdcpp_user="air",
            airdcpp_pass="pass",
            bridge_api_key="api",
            bridge_username="arr",
            bridge_password="secret",
        )
    )
    with respx.mock:
        respx.get("http://airdcpp/api/v1/queue/bundles/0/1000").mock(return_value=httpx.Response(503, text="offline"))
        with TestClient(app) as client:
            assert client.get("/api/v2/app/version").status_code == 403
            login = client.post("/api/v2/auth/login", data={"username": "arr", "password": "secret"})
            assert login.text == "Ok."
            assert client.get("/api/v2/app/version").text == "v4.3.9"
            assert client.get("/api/v2/torrents/info").status_code == 502


def test_torznab_rejects_bad_api_key(tmp_path):
    app = create_app(
        settings(
            tmp_path,
            testing=False,
            airdcpp_user="air",
            airdcpp_pass="pass",
            bridge_api_key="api",
            bridge_username="arr",
            bridge_password="secret",
        )
    )
    with TestClient(app) as client:
        response = client.get("/torznab/api", params={"t": "caps", "apikey": "bad"})
        assert response.status_code == 401
        assert "API key" in response.text


def test_browse_endpoint_requires_api_key(tmp_path):
    app = create_app(
        settings(
            tmp_path,
            testing=False,
            airdcpp_user="air",
            airdcpp_pass="pass",
            bridge_api_key="api",
            bridge_username="arr",
            bridge_password="secret",
        )
    )
    with TestClient(app) as client:
        assert client.get("/browse/missing").status_code == 401
        assert client.get("/browse/missing", params={"apikey": "api"}).status_code == 404


def test_qbittorrent_contract_and_download_lifecycle(tmp_path):
    app = create_app(settings(tmp_path))
    release = SearchResult(release_id="a" * 40, name="Movie.mkv", size=100, tth="TTH", languages=["Spanish"])
    with respx.mock:
        respx.get("http://airdcpp/api/v1/hubs").mock(return_value=httpx.Response(200, json=[]))
        respx.get("http://airdcpp/api/v1/queue/bundles/0/1000").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": 88,
                        "name": "Movie.mkv",
                        "size": 100,
                        "downloaded_bytes": 100,
                        "speed": 0,
                        "seconds_left": 0,
                        "status": {"completed": True},
                        "time_finished": 10,
                    }
                ],
            )
        )
        respx.post("http://airdcpp/api/v1/search").mock(return_value=httpx.Response(200, json={"id": 42}))
        respx.post("http://airdcpp/api/v1/search/42/hub_search").mock(return_value=httpx.Response(204))
        respx.get("http://airdcpp/api/v1/search/42/results/0/1000").mock(
            return_value=httpx.Response(
                200,
                json=[{"id": 7, "name": "Movie.mkv", "size": 100, "tth": "TTH", "type": {"id": "file"}}],
            )
        )
        respx.post("http://airdcpp/api/v1/search/42/results/7/download").mock(
            return_value=httpx.Response(200, json={"bundle_info": {"id": 88}})
        )
        respx.delete("http://airdcpp/api/v1/search/42").mock(return_value=httpx.Response(204))
        respx.post("http://airdcpp/api/v1/queue/bundles/88/remove").mock(return_value=httpx.Response(204))

        with TestClient(app) as client:
            asyncio.run(app.state.repository.save_release(release))
            assert client.get("/health/ready").status_code == 200
            redirect = client.get(f"/download/{release.release_id}.torrent", follow_redirects=False)
            assert redirect.status_code == 302
            assert "dn=Movie.mkv" in redirect.headers["location"]
            assert "tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce" in redirect.headers["location"]
            assert client.get("/download/unknown.torrent", follow_redirects=False).status_code == 404
            assert client.get("/api/v2/app/preferences").json()["save_path"] == "/downloads"
            assert set(client.get("/api/v2/torrents/categories").json()) == {
                "radarr",
                "sonarr",
                "radarr4k",
                "sonarr4k",
            }

            magnet = f"magnet:?xt=urn:btih:{release.release_id}&dn=Movie.mkv"
            assert client.post("/api/v2/torrents/add", data={"urls": magnet, "category": "radarr"}).status_code == 200
            info = client.get("/api/v2/torrents/info", params={"category": "radarr"}).json()
            assert info[0]["state"] == "pausedUP"
            assert info[0]["ratio_limit"] == info[0]["ratio"]
            assert info[0]["completed"] == 100
            assert info[0]["completion_on"] == 10
            assert info[0]["ratio"] == 1.5
            assert info[0]["name"] == "Movie.mkv"
            assert info[0]["content_path"].endswith("/Movie.mkv")
            assert client.get("/api/v2/sync/maindata").json()["full_update"] is True
            assert client.get("/api/v2/torrents/properties", params={"hash": release.release_id}).status_code == 200
            assert client.get("/api/v2/torrents/files", params={"hash": release.release_id}).json()[0]["index"] == 0
            assert (
                client.post(
                    "/api/v2/torrents/setCategory", data={"hashes": release.release_id, "category": "sonarr"}
                ).status_code
                == 200
            )
            assert client.post("/api/v2/torrents/setShareLimits").status_code == 200
            assert client.post("/api/v2/torrents/createCategory", data={"category": "radarr4k"}).status_code == 200
            assert (
                client.post(
                    "/api/v2/torrents/delete", data={"hashes": release.release_id, "deleteFiles": "false"}
                ).status_code
                == 200
            )
            assert client.get("/api/v2/torrents/info").json() == []


def test_qbittorrent_rejects_invalid_inputs(tmp_path):
    app = create_app(settings(tmp_path))
    with TestClient(app) as client:
        assert client.post("/api/v2/torrents/add", data={}).status_code == 400
        assert client.post("/api/v2/torrents/add", data={"urls": "magnet:?xt=urn:btih:missing"}).status_code == 502
        assert client.post("/api/v2/torrents/setCategory", data={"category": "other"}).status_code == 400
        assert client.post("/api/v2/torrents/createCategory", data={"category": "other"}).status_code == 400
        assert client.get("/api/v2/torrents/properties", params={"hash": "missing"}).status_code == 404
        assert client.get("/api/v2/torrents/files", params={"hash": "missing"}).json() == []


def test_qbittorrent_categories_are_configurable_and_isolated(tmp_path):
    app = create_app(settings(tmp_path, download_categories=" radarr4k, SONARR4K,radarr4k "))
    with TestClient(app) as client:
        assert set(client.get("/api/v2/torrents/categories").json()) == {"radarr4k", "sonarr4k"}
        assert client.post("/api/v2/torrents/createCategory", data={"category": "RADARR4K"}).status_code == 200
        assert client.post("/api/v2/torrents/createCategory", data={"category": "radarr"}).status_code == 400


def test_qbittorrent_logout_revokes_session_on_server(tmp_path):
    app = create_app(
        settings(
            tmp_path,
            testing=False,
            airdcpp_user="air",
            airdcpp_pass="pass",
            bridge_api_key="api",
            bridge_username="arr",
            bridge_password="secret",
        )
    )
    with TestClient(app) as client:
        login = client.post("/api/v2/auth/login", data={"username": "arr", "password": "secret"})
        assert login.text == "Ok."
        sid = login.cookies["SID"]
        assert client.get("/api/v2/app/version").status_code == 200
        assert client.post("/api/v2/auth/logout").text == "Ok."
        # Reutilizar la cookie antigua debe fallar tras revocar la sesión en el servidor.
        client.cookies.set("SID", sid)
        assert client.get("/api/v2/app/version").status_code == 403


def test_torznab_search_success_error_and_unsupported_operation(tmp_path):
    app = create_app(settings(tmp_path, search_min_accepted_results=1))
    with respx.mock:
        respx.post("http://airdcpp/api/v1/search").mock(
            side_effect=[httpx.Response(200, json={"id": 5}), httpx.Response(503, text="down")]
        )
        respx.post("http://airdcpp/api/v1/search/5/hub_search").mock(return_value=httpx.Response(204))
        respx.get("http://airdcpp/api/v1/search/5/results/0/1000").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "Matrix.1999.1080p.mkv",
                        "size": 800 * 1024 * 1024,
                        "tth": "TTHMATRIX",
                        "type": {"id": "file"},
                    }
                ],
            )
        )
        respx.delete("http://airdcpp/api/v1/search/5").mock(return_value=httpx.Response(204))

        with TestClient(app) as client:
            bad_op = client.get("/torznab/api", params={"t": "music", "q": "Matrix"})
            assert bad_op.status_code == 400
            assert 'code="200"' in bad_op.text

            bad_season = client.get("/torznab/api", params={"t": "tvsearch", "q": "Show", "season": "abc"})
            assert bad_season.status_code == 400
            assert 'code="201"' in bad_season.text

            empty_tv = client.get("/torznab/api", params={"t": "tvsearch", "season": "", "ep": ""})
            assert empty_tv.status_code == 200
            assert 'name="category" value="5000"' in empty_tv.text

            ok = client.get("/torznab/api", params={"t": "movie", "q": "Matrix 1999", "cat": "2000"})
            assert ok.status_code == 200
            assert "Matrix.1999.1080p.mkv" in ok.text

            paged = client.get(
                "/torznab/api", params={"t": "movie", "q": "Matrix 1999", "cat": "2000", "limit": "10", "offset": "1"}
            )
            assert paged.status_code == 200
            assert "Matrix.1999.1080p.mkv" not in paged.text

            fail = client.get("/torznab/api", params={"t": "movie", "q": "Other 2020", "cat": "2000"})
            assert fail.status_code == 503
            assert 'code="900"' in fail.text


def test_qbittorrent_marks_missing_bundle_as_error(tmp_path):
    app = create_app(settings(tmp_path))
    release = SearchResult(release_id="c" * 40, name="Vanished.mkv", size=100, tth="TTHV")
    with respx.mock:
        respx.get("http://airdcpp/api/v1/queue/bundles/0/1000").mock(return_value=httpx.Response(200, json=[]))
        respx.post("http://airdcpp/api/v1/search").mock(return_value=httpx.Response(200, json={"id": 9}))
        respx.post("http://airdcpp/api/v1/search/9/hub_search").mock(return_value=httpx.Response(204))
        respx.get("http://airdcpp/api/v1/search/9/results/0/1000").mock(
            return_value=httpx.Response(
                200,
                json=[{"id": 1, "name": "Vanished.mkv", "size": 100, "tth": "TTHV", "type": {"id": "file"}}],
            )
        )
        respx.post("http://airdcpp/api/v1/search/9/results/1/download").mock(
            return_value=httpx.Response(200, json={"bundle_info": {"id": 99}})
        )
        respx.delete("http://airdcpp/api/v1/search/9").mock(return_value=httpx.Response(204))

        with TestClient(app) as client:
            asyncio.run(app.state.repository.save_release(release))
            magnet = f"magnet:?xt=urn:btih:{release.release_id}&dn=Vanished.mkv"
            assert client.post("/api/v2/torrents/add", data={"urls": magnet, "category": "radarr"}).status_code == 200
            info = client.get("/api/v2/torrents/info", params={"category": "radarr"}).json()
            assert info[0]["state"] == "error"


def test_uppercase_infohash_is_normalized_across_endpoints(tmp_path):
    app = create_app(settings(tmp_path))
    release = SearchResult(release_id="a" * 40, name="Upper.mkv", size=100, tth="TTHU")
    upper_id = release.release_id.upper()
    with respx.mock:
        respx.post("http://airdcpp/api/v1/search").mock(return_value=httpx.Response(200, json={"id": 12}))
        respx.post("http://airdcpp/api/v1/search/12/hub_search").mock(return_value=httpx.Response(204))
        respx.get("http://airdcpp/api/v1/search/12/results/0/1000").mock(
            return_value=httpx.Response(
                200,
                json=[{"id": 1, "name": "Upper.mkv", "size": 100, "tth": "TTHU", "type": {"id": "file"}}],
            )
        )
        respx.post("http://airdcpp/api/v1/search/12/results/1/download").mock(
            return_value=httpx.Response(200, json={"bundle_info": {"id": 77}})
        )
        respx.delete("http://airdcpp/api/v1/search/12").mock(return_value=httpx.Response(204))

        with TestClient(app) as client:
            asyncio.run(app.state.repository.save_release(release))
            assert client.get(f"/download/{upper_id}.torrent", follow_redirects=False).status_code == 302
            magnet = f"magnet:?xt=urn:btih:{upper_id}&dn=Upper.mkv"
            assert client.post("/api/v2/torrents/add", data={"urls": magnet, "category": "radarr"}).status_code == 200
            assert client.get("/api/v2/torrents/properties", params={"hash": upper_id}).status_code == 200
            assert len(client.get("/api/v2/torrents/files", params={"hash": upper_id}).json()) == 1
            respx.get("http://airdcpp/api/v1/queue/bundles/0/1000").mock(return_value=httpx.Response(200, json=[]))
            assert len(client.get("/api/v2/torrents/info", params={"hashes": upper_id}).json()) == 1
            assert client.get("/api/v2/torrents/info", params={"hashes": "0" * 40}).json() == []


def _bundle_state_app(tmp_path, bundle, **overrides):
    app = create_app(settings(tmp_path, **overrides))
    record = DownloadRecord(
        download_id="b" * 40, release_id="b" * 40, bundle_id="88", category="sonarr", name="Show S01", added_on=1
    )
    respx.get("http://airdcpp/api/v1/queue/bundles/0/1000").mock(
        return_value=httpx.Response(200, json=[{"id": 88, "name": "Show S01", "size": 1000, **bundle}])
    )
    return app, record


async def _store(app, record):
    await app.state.repository.save_release(SearchResult(release_id=record.release_id, name=record.name, size=1000))
    await app.state.repository.save_download(record)


@respx.mock
def test_completed_download_is_paused_with_reached_ratio_so_arr_can_move(tmp_path):
    app, record = _bundle_state_app(
        tmp_path, {"downloaded_bytes": 1000, "status": {"downloaded": True, "completed": True}, "time_finished": 5}
    )
    with TestClient(app) as client:
        asyncio.run(_store(app, record))
        (item,) = client.get("/api/v2/torrents/info").json()
        assert item["state"] == "pausedUP"
        assert item["progress"] == 1.0
        assert item["ratio"] == item["ratio_limit"] == 1.5
        assert item["seeding_time_limit"] == item["inactive_seeding_time_limit"] == -1


@respx.mock
def test_completed_seeding_keeps_legacy_uploading_state(tmp_path):
    app, record = _bundle_state_app(
        tmp_path, {"downloaded_bytes": 1000, "status": {"completed": True}}, completed_seeding=True
    )
    with TestClient(app) as client:
        asyncio.run(_store(app, record))
        (item,) = client.get("/api/v2/torrents/info").json()
        assert item["state"] == "uploading"
        assert item["ratio_limit"] == -1


@respx.mock
def test_download_is_not_completed_until_airdcpp_validates_the_bundle(tmp_path):
    # 99,95 % descargado y AirDC++ aún validando: no es "terminado" (antes bastaba >= 0,999).
    app, record = _bundle_state_app(
        tmp_path, {"downloaded_bytes": 1000, "status": {"downloaded": True, "completed": False}}
    )
    with TestClient(app) as client:
        asyncio.run(_store(app, record))
        (item,) = client.get("/api/v2/torrents/info").json()
        assert item["state"] == "downloading"
        assert item["progress"] == 0.999
        assert item["ratio_limit"] == -2


@respx.mock
def test_without_status_flag_only_full_progress_is_completed(tmp_path):
    app, record = _bundle_state_app(tmp_path, {"downloaded_bytes": 9995})
    respx.get("http://airdcpp/api/v1/queue/bundles/0/1000").mock(
        return_value=httpx.Response(
            200, json=[{"id": 88, "name": "Show S01", "size": 10000, "downloaded_bytes": 9995, "status": {}}]
        )
    )
    with TestClient(app) as client:
        asyncio.run(_store(app, record))
        assert client.get("/api/v2/torrents/info").json()[0]["state"] == "downloading"


@respx.mock
def test_completed_zero_ratio_sets_zero_seeding_time_limit(tmp_path):
    app, record = _bundle_state_app(
        tmp_path,
        {"downloaded_bytes": 1000, "status": {"completed": True}},
        completed_ratio=0.0,
    )
    with TestClient(app) as client:
        asyncio.run(_store(app, record))
        (item,) = client.get("/api/v2/torrents/info").json()
        assert item["state"] == "pausedUP"
        assert item["ratio"] == 0.0
        assert item["ratio_limit"] == -1
        assert item["seeding_time_limit"] == 0
