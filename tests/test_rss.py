import json
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import Settings
from app.main import create_app
from app.models import SearchResult, WatchlistItem
from app.services.airdcpp import AirDCClient
from app.services.database import Repository
from app.services.metadata import MediaMetadata
from app.services.rss import build_target_key, compute_next_check


def test_parse_arr_instances_compact_and_json():
    s1 = Settings(
        testing=True,
        rss_arr_instances=SecretStr(
            "radarr|http://radarr:7878/|KEY1, radarr4k|http://radarr4k:7879|KEY2, sonarr|http://sonarr:8989|KEY3"
        ),
    )
    assert s1.parsed_arr_instances() == [
        ("radarr", "radarr", "http://radarr:7878", "KEY1"),
        ("radarr4k", "radarr", "http://radarr4k:7879", "KEY2"),
        ("sonarr", "sonarr", "http://sonarr:8989", "KEY3"),
    ]

    s2 = Settings(
        testing=True,
        rss_arr_instances=SecretStr(
            json.dumps([{"name": "sonarr-4k", "url": "http://sonarr4k:8990/", "api_key": "K4"}])
        ),
    )
    assert s2.parsed_arr_instances() == [("sonarr-4k", "sonarr", "http://sonarr4k:8990", "K4")]

    with pytest.raises(ValueError, match="no soportado"):
        Settings(testing=True, rss_arr_instances=SecretStr("bazarr|http://bazarr:6767|KEY")).parsed_arr_instances()


def test_compute_next_check_grace_period_and_exponential_backoff():
    now = 1_800_000_000
    # Estreno de hace 2 horas con margen de 12h -> espera 10h más para dar prioridad a Prowlarr
    recent_release = WatchlistItem(
        target_key="movie:tmdb:1",
        media_type="movie",
        category="2000",
        title="Nueva",
        released_at=now - 2 * 3600,
        created_at=now,
        check_count=0,
    )
    assert compute_next_check(recent_release, now, had_new_hit=False, min_missing_age_hours=12.0) == now + 10 * 3600

    # Estreno de hace 2 días (<7d), intento 1 -> 4 horas
    fresh = recent_release.model_copy(update={"released_at": now - 2 * 86400, "check_count": 1})
    assert compute_next_check(fresh, now, had_new_hit=False, min_missing_age_hours=12.0) == now + 4 * 3600

    # Faltante de 15 días, intento 5 -> 18 horas
    medium = recent_release.model_copy(update={"released_at": now - 15 * 86400, "check_count": 5})
    assert compute_next_check(medium, now, had_new_hit=False, min_missing_age_hours=12.0) == now + 18 * 3600

    # Backlog viejo (>30d), intento 10 -> 4 días; intento 16 -> 7 días
    old = recent_release.model_copy(update={"released_at": now - 90 * 86400, "check_count": 10})
    assert compute_next_check(old, now, had_new_hit=False, min_missing_age_hours=12.0) == now + 4 * 86400
    ancient = old.model_copy(update={"check_count": 16})
    assert compute_next_check(ancient, now, had_new_hit=False, min_missing_age_hours=12.0) == now + 7 * 86400

    # Con hallazgo nuevo -> enfriamiento de 24 horas
    assert compute_next_check(fresh, now, had_new_hit=True, min_missing_age_hours=12.0) == now + 24 * 3600


async def test_persistent_folder_inspection_cache_avoids_repeated_filelists(tmp_path):
    repo = Repository(tmp_path / "bridge.db")
    await repo.initialize()

    filelist_opens = 0
    locations: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal filelist_opens
        path = request.url.path
        if path == "/api/v1/filelists" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/api/v1/filelists" and request.method == "POST":
            filelist_opens += 1
            payload = json.loads(request.content.decode())
            cid = payload["user"]["cid"]
            locations[cid] = payload["directory"]
            return httpx.Response(200, json={"id": cid})
        if path.startswith("/api/v1/filelists/") and "/items/" in path:
            cid = path.split("/")[4]
            loc = locations[cid]
            return httpx.Response(
                200,
                json={
                    "list_path": loc,
                    "items": [
                        {
                            "name": "Temporada 1",
                            "path": f"{loc}Temporada 1/",
                            "size": 10 * 1024**3,
                            "type": {"id": "directory", "files": 10, "directories": 0},
                        }
                    ],
                },
            )
        if path.startswith("/api/v1/filelists/") and request.method == "GET":
            cid = path.split("/")[4]
            return httpx.Response(200, json={"state": {"id": "loaded"}, "location": {"path": locations[cid]}})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = AirDCClient(http, Settings(testing=True, airdcpp_url="http://airdcpp"), repository=repo)

    raw_folder = [
        {
            "id": 1,
            "name": "Teen Titans Go!",
            "path": "/Series/Teen Titans Go!/",
            "size": 50 * 1024**3,
            "type": {"id": "directory", "files": 26, "directories": 1},
            "users": {"count": 1, "user": {"cid": "CID-PEER-1", "hub_url": "adc://hub"}},
        }
    ]
    # 1ª vez buscando S06: abre lista parcial, confirma que no está S06 y cachea 'invalid'
    await client._inspect_ambiguous_season_folders(raw_folder, "Teen Titans Go!", 6)
    assert filelist_opens == 1

    # 2ª vez con mismo tamaño y ficheros: HIT de caché -> 0 aperturas de lista parcial al peer!
    await client._inspect_ambiguous_season_folders(raw_folder, "Teen Titans Go!", 6)
    assert filelist_opens == 1

    # 3ª vez: el peer sube la temporada 6 (cambia size y directories) -> invalida caché y re-inspecciona!
    raw_updated = [
        {
            **raw_folder[0],
            "size": 65 * 1024**3,
            "type": {"id": "directory", "files": 52, "directories": 2},
        }
    ]
    await client._inspect_ambiguous_season_folders(raw_updated, "Teen Titans Go!", 6)
    assert filelist_opens == 2
    await http.aclose()


async def test_arr_sync_dedup_season_grouping_and_rss_feed(tmp_path):
    now_dt = datetime.now(UTC)
    old_iso = (now_dt - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    brand_new_iso = (now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    future_iso = (now_dt + timedelta(days=5)).isoformat().replace("+00:00", "Z")

    radarr_movies = [
        {
            "id": 1,
            "title": "Matrix",
            "year": 1999,
            "tmdbId": 603,
            "imdbId": "tt0133093",
            "monitored": True,
            "hasFile": False,
            "isAvailable": True,
            "digitalRelease": old_iso,
        },
        {
            "id": 2,
            "title": "Estreno Reciente",
            "year": 2026,
            "tmdbId": 9999,
            "monitored": True,
            "hasFile": False,
            "isAvailable": True,
            "digitalRelease": brand_new_iso,
        },
        {
            "id": 3,
            "title": "Sin Estrenar",
            "year": 2027,
            "tmdbId": 8888,
            "monitored": True,
            "hasFile": False,
            "isAvailable": False,
            "digitalRelease": future_iso,
        },
    ]

    sonarr_series = [{"id": 10, "title": "Lucifer", "year": 2016, "tvdbId": 295685, "imdbId": "tt4052886"}]
    sonarr_missing = {
        "totalRecords": 5,
        "records": [
            # 3 episodios faltantes en S05 -> se agrupa en 1 única búsqueda de temporada S05
            {
                "seriesId": 10,
                "seasonNumber": 5,
                "episodeNumber": 1,
                "monitored": True,
                "hasFile": False,
                "airDateUtc": old_iso,
            },
            {
                "seriesId": 10,
                "seasonNumber": 5,
                "episodeNumber": 2,
                "monitored": True,
                "hasFile": False,
                "airDateUtc": old_iso,
            },
            {
                "seriesId": 10,
                "seasonNumber": 5,
                "episodeNumber": 3,
                "monitored": True,
                "hasFile": False,
                "airDateUtc": old_iso,
            },
            # 1 episodio faltante en S06 -> búsqueda individual S06E01
            {
                "seriesId": 10,
                "seasonNumber": 6,
                "episodeNumber": 1,
                "monitored": True,
                "hasFile": False,
                "airDateUtc": old_iso,
            },
            # Episodio futuro -> se ignora
            {
                "seriesId": 10,
                "seasonNumber": 6,
                "episodeNumber": 2,
                "monitored": True,
                "hasFile": False,
                "airDateUtc": future_iso,
            },
        ],
    }

    settings = Settings(
        data_dir=tmp_path,
        testing=True,
        rss_enabled=True,
        rss_min_missing_age_hours=12.0,
        rss_max_searches_per_hour=2,
        rss_max_searches_per_day=5,
        rss_arr_instances=SecretStr(
            "radarr|http://radarr.local|KEY-R1,radarr4k|http://radarr4k.local|KEY-R2,sonarr|http://sonarr.local|KEY-S1"
        ),
    )
    app = create_app(settings)
    with TestClient(app) as client:
        # Antes de encontrar nada, /api?t=movie devuelve el dummy de validación para que pase Test en *arr
        resp_empty = client.get("/api?t=movie&cat=2000")
        assert resp_empty.status_code == 200
        assert "Resultado de validación" in resp_empty.text

        # Mockear respuestas HTTP de Radarr, Radarr-4K (duplicando Matrix!) y Sonarr
        async def fake_arr_get(url: str, _api_key: str, path: str):
            if "radarr" in url and path == "/api/v3/movie":
                return radarr_movies
            if "sonarr" in url and path == "/api/v3/series":
                return sonarr_series
            if "sonarr" in url and path.startswith("/api/v3/wanted/missing"):
                return sonarr_missing
            return []

        rss = app.state.rss_service
        rss._arr_get = fake_arr_get

        total_targets, removed = await rss.sync_arr_wanted()
        # Matrix (deduplicado entre radarr+radarr4k) + Estreno Reciente + Lucifer S05 + Lucifer S06E01 = 4
        assert total_targets == 4
        assert removed == 0

        # Simular hub conectado + resultado real para la primera búsqueda del worker
        async def fake_connected():
            return True

        async def fake_details(query, imdb_id, tmdb_id, tvdb_id, media_type):
            if tmdb_id == "603":
                return MediaMetadata(titles=["Matrix"], year="1999", canonical_title="Matrix")
            return MediaMetadata(titles=["Lucifer"], year="2016", canonical_title="Lucifer")

        async def fake_search(variants, season=None, extensions=(), folder_filter=None, **kwargs):
            if season == 5:
                return [
                    SearchResult(
                        release_id="c" * 40,
                        name="Lucifer S05 1080p WEB-DL SPANISH",
                        size=20 * 1024**3,
                        item_type="bundle",
                        published_at=1500000000,  # Fecha vieja en disco -> RSS debe usar discovered_at actual!
                    )
                ]
            if any("S06E01" in v or "6x01" in v for v in variants):
                return []
            return [
                SearchResult(
                    release_id="a" * 40,
                    name="Matrix (1999) 2160p BDRemux SPANISH.mkv",
                    size=45 * 1024**3,
                    item_type="file",
                    tth="TTHMATRIX4K",
                    published_at=1500000000,
                )
            ]

        app.state.airdcpp.has_connected_hub = fake_connected
        app.state.search_service.metadata.details = fake_details
        app.state.airdcpp.search = fake_search

        # Ejecutar 2 comprobaciones (hasta el presupuesto rss_max_searches_per_hour=2)
        item1, hits1 = await rss.check_one_due_item()
        item2, hits2 = await rss.check_one_due_item()
        assert item1 is not None and item2 is not None
        assert hits1 + hits2 >= 1

        # 3ª comprobación bloqueada por presupuesto horario (max=2/h) -> seguridad anti-flood!
        item3, hits3 = await rss.check_one_due_item()
        assert item3 is None and hits3 == 0

        # Comprobar feed RSS real de películas o series según qué tocó
        rss_movie_resp = client.get("/api?t=movie&cat=2000&offset=0&limit=10")
        rss_tv_resp = client.get("/api?t=tvsearch&cat=5000&offset=0&limit=10")
        combined_xml = rss_movie_resp.text + rss_tv_resp.text
        assert "Resultado de validación" not in rss_movie_resp.text or "Resultado de validación" not in rss_tv_resp.text
        assert (
            "Matrix (1999) 2160p BDRemux SPANISH.mkv" in combined_xml
            or "Lucifer S05 1080p WEB-DL SPANISH" in combined_xml
        )

        # Comprobar paginación con offset > total devuelve XML válido vacío (no dummy!)
        page2 = client.get("/api?t=movie&cat=2000&offset=50&limit=10")
        assert page2.status_code == 200
        root = ET.fromstring(page2.text)
        assert root.findall(".//item") == []

        # Comprobar /health/rss no expone API keys ni URLs
        health = client.get("/health/rss")
        assert health.status_code == 200
        body = health.text
        assert "KEY-R1" not in body and "radarr.local" not in body
        data = health.json()
        assert data["enabled"] is True
        assert data["searches_last_hour"] == 2
        assert data["max_per_hour"] == 2

        # Cuando Prowlarr descarga Matrix (hasFile=True), el siguiente sync la retira de la watchlist!
        radarr_movies[0]["hasFile"] = True
        total_after, removed_after = await rss.sync_arr_wanted()
        assert total_after == 3
        assert removed_after == 1


async def test_passive_zero_config_watchlist_and_grab_cleanup(tmp_path):
    settings = Settings(data_dir=tmp_path, testing=True, rss_enabled=True)
    app = create_app(settings)
    with TestClient(app) as client:

        async def fake_details(*_args, **_kwargs):
            return MediaMetadata(titles=["Origen"], year="2010", canonical_title="Origen")

        async def fake_search(*_args, **_kwargs):
            return []

        app.state.search_service.metadata.details = fake_details
        app.state.airdcpp.search = fake_search

        # Búsqueda sin resultados -> se registra en watchlist pasiva automáticamente (Zero-Config)
        resp = client.get("/api?t=movie&q=Origen&tmdbid=27205")
        assert resp.status_code == 200
        stats = await app.state.repository.rss_stats()
        assert stats["watchlist"] == 1

        # Simular que más tarde aparece un resultado y entra en rss_items
        wl_item = WatchlistItem(
            target_key=build_target_key("movie", tmdb_id="27205"),
            source="passive",
            media_type="movie",
            category="2000",
            title="Origen",
            tmdb_id="27205",
        )
        res = SearchResult(
            release_id="d" * 40,
            name="Origen (2010) 1080p BluRay SPANISH.mkv",
            size=10 * 1024**3,
            item_type="file",
            tth="TTHORIGEN",
        )
        now = int(time.time())
        assert await app.state.repository.record_rss_results(wl_item, [res], now) == 1
        # Segunda vez el mismo release_id -> 0 nuevos (discovered_at inmutable)
        assert await app.state.repository.record_rss_results(wl_item, [res], now + 600) == 0

        # prune_old_releases NO debe borrar releases vivos en rss_items
        assert await app.state.repository.prune_old_releases(max_age_seconds=-10) == 0
        assert await app.state.repository.get_release("d" * 40) is not None

        # Cuando *arr hace grab por /api/v2/torrents/add -> se borra la entrada pasiva de watchlist
        async def fake_download(_rel):
            return "bundle-99"

        app.state.airdcpp.download = fake_download
        grab = client.post(
            "/api/v2/torrents/add",
            data={"urls": f"magnet:?xt=urn:btih:{'d' * 40}", "category": "radarr"},
        )
        assert grab.status_code == 200
        stats_after = await app.state.repository.rss_stats()
        assert stats_after["watchlist"] == 0


async def test_rss_worker_yields_to_interactive_searches(tmp_path):
    settings = Settings(data_dir=tmp_path, testing=True, rss_enabled=True)
    app = create_app(settings)
    with TestClient(app):
        # Simular búsqueda interactiva recién hecha
        app.state.airdcpp._last_interactive_at = time.monotonic()
        assert app.state.airdcpp.is_busy_for_background(cooldown=45.0) is True
        item, hits = await app.state.rss_service.check_one_due_item()
        assert item is None and hits == 0


async def test_ongoing_season_searches_individual_episodes_and_rss_curates_results(tmp_path):
    from app.services.rss import VirtualRssService

    now_dt = datetime.now(UTC)
    old_iso = (now_dt - timedelta(days=3)).isoformat().replace("+00:00", "Z")

    # Temporada S07 en emisión (5 emitidos de 8 totales, faltan 3): debe crear 3 objetivos individuales, no pack!
    # Temporada S06 terminada (10 de 10 totales, faltan 4): debe crear 1 pack de temporada S06!
    sonarr_series = [
        {
            "id": 20,
            "title": "Astrid",
            "year": 2019,
            "tvdbId": 361330,
            "seasons": [
                {"seasonNumber": 6, "statistics": {"episodeCount": 10, "totalEpisodeCount": 10}},
                {"seasonNumber": 7, "statistics": {"episodeCount": 5, "totalEpisodeCount": 8}},
            ],
        }
    ]
    sonarr_missing = {
        "totalRecords": 7,
        "records": [
            {
                "seriesId": 20,
                "seasonNumber": s,
                "episodeNumber": ep,
                "monitored": True,
                "hasFile": False,
                "airDateUtc": old_iso,
            }
            for s, ep in ((7, 3), (7, 4), (7, 5), (6, 1), (6, 2), (6, 3), (6, 4))
        ],
    }

    settings = Settings(
        data_dir=tmp_path,
        testing=True,
        rss_enabled=True,
        rss_arr_instances=SecretStr("sonarr|http://sonarr.local|KEY-S"),
    )
    app = create_app(settings)
    with TestClient(app):
        rss = app.state.rss_service

        async def fake_arr_get(_url, _key, path):
            if path == "/api/v3/series":
                return sonarr_series
            return sonarr_missing

        rss._arr_get = fake_arr_get
        total, _ = await rss.sync_arr_wanted()
        # S06 pack (1) + S07E03, S07E04, S07E05 (3) = 4 objetivos!
        assert total == 4

    # Curado de resultados RSS: deduplica copias idénticas y equilibra 2160p + 1080p sin saturar con 20 copias
    gib = 1024**3
    many = [
        SearchResult(release_id=f"u{i}" * 20, name=f"Film (2025) 2160p Remux v{i}.mkv", size=40 * gib)
        for i in range(6)
    ] + [
        # Duplicado exacto de otro peer (mismo nombre y tamaño)
        SearchResult(release_id="dup" + "0" * 37, name="Film (2025) 2160p Remux v0.mkv", size=40 * gib),
    ] + [
        SearchResult(release_id=f"f{i}" * 20, name=f"Film (2025) 1080p WEB-DL v{i}.mkv", size=8 * gib)
        for i in range(6)
    ]
    curated = VirtualRssService._curate_rss_results(many, limit=8)
    assert len(curated) == 8
    assert sum("2160p" in r.name for r in curated) == 4
    assert sum("1080p" in r.name for r in curated) == 4
    assert len({r.name for r in curated}) == 8


async def test_persistent_budget_and_cross_peer_dedup_and_subcategories(tmp_path):
    from app.utils.xml import rss_feed_xml

    repo = Repository(tmp_path / "bridge.db")
    await repo.initialize()

    # Presupuesto persistente en SQLite (sobrevive a reinicios del contenedor)
    now = int(time.time())
    await repo.record_rss_search_event(now - 7200)  # hace 2h -> cuenta en día, no en hora
    await repo.record_rss_search_event(now - 300)  # hace 5m -> cuenta en hora y día
    repo2 = Repository(tmp_path / "bridge.db")
    assert await repo2.rss_budget_counts(now) == (1, 2)

    # Deduplicación entre peers distintos compartiendo exactamente el mismo pack (distinto release_id)
    item = WatchlistItem(
        target_key="tv:tvdb:81189:s02",
        source="arr",
        media_type="tv",
        category="5000",
        title="Breaking Bad",
        tvdb_id="81189",
        season=2,
    )
    r_peer_a = SearchResult(
        release_id="1" * 40,
        name="Breaking Bad (2008) S02 2160p WEB-DL SPANISH",
        size=40 * 1024**3,
        item_type="bundle",
    )
    r_peer_b = SearchResult(
        release_id="2" * 40,
        name="Breaking Bad (2008) S02 2160p WEB-DL SPANISH",
        size=40 * 1024**3 + 5 * 1024**2,  # misma cubeta de 100 MB
        item_type="bundle",
    )
    assert await repo.record_rss_results(item, [r_peer_a], now) == 1
    assert await repo.record_rss_results(item, [r_peer_b], now + 600) == 0

    # Subcategorías Torznab emitidas junto a la categoría base (5000 + 5045 para 2160p)
    feed_items, total = await repo.list_rss_items("5000")
    assert total == 1
    xml = rss_feed_xml(feed_items, "http://bridge", "KEY", offset=0, total=total)
    assert 'name="category" value="5000"' in xml
    assert 'name="category" value="5045"' in xml


async def test_watchlist_incinemas_transition_language_balance_and_no_tmdb_fallback(tmp_path):
    from app.services.rss import VirtualRssService

    repo = Repository(tmp_path / "bridge.db")
    await repo.initialize()
    now = int(time.time())

    # 1. Película con released_at > 0 degradada a inCinemas (released_at=0) actualiza fecha y next_check_at
    old_item = WatchlistItem(
        target_key="movie:tmdb:1170608",
        source="arr",
        media_type="movie",
        category="2000",
        title="Dune: Parte tres",
        year="2026",
        tmdb_id="1170608",
        released_at=now - 3 * 86400,
        created_at=now - 3600,
        next_check_at=now - 3600,
        check_count=0,
    )
    await repo.sync_arr_watchlist([old_item], {"movie"}, now)

    incinemas_item = old_item.model_copy(update={"released_at": 0, "next_check_at": now + 18 * 3600})
    await repo.sync_arr_watchlist([incinemas_item], {"movie"}, now)
    stored = await repo.get_watchlist_item("movie:tmdb:1170608")
    assert stored is not None
    assert stored.released_at == 0
    assert stored.next_check_at == now + 18 * 3600

    # Segundo sync sin cambios no debe deslizar next_check_at hacia adelante
    incinemas_later = incinemas_item.model_copy(update={"next_check_at": now + 20 * 3600})
    await repo.sync_arr_watchlist([incinemas_later], {"movie"}, now + 7200)
    stored2 = await repo.get_watchlist_item("movie:tmdb:1170608")
    assert stored2 is not None
    assert stored2.next_check_at == now + 18 * 3600

    # Simular que ya fue revisada 10 veces en cines y hoy sale en digital -> despierta con check_count=0
    await repo.update_watchlist_check("movie:tmdb:1170608", now, now + 7 * 86400, 10, 0, False)
    digital_item = old_item.model_copy(update={"released_at": now, "next_check_at": now + 12 * 3600})
    await repo.sync_arr_watchlist([digital_item], {"movie"}, now + 60)
    woken = await repo.get_watchlist_item("movie:tmdb:1170608")
    assert woken is not None
    assert woken.released_at == now
    assert woken.check_count == 0
    assert woken.next_check_at == now + 12 * 3600

    # 2. Equilibrio de idiomas en _curate_rss_results (5 EN + 2 ES en 2160p -> 2 EN + 2 ES)
    gib = 1024**3
    multilang = [
        SearchResult(
            release_id=f"e{i}" * 20,
            name=f"Film (2026) 2160p WEB-DL v{i}.mkv",
            size=20 * gib,
            languages=["English"],
        )
        for i in range(5)
    ] + [
        SearchResult(
            release_id=f"s{i}" * 20,
            name=f"Film (2026) 2160p WEB-DL SPANISH v{i}.mkv",
            size=18 * gib,
            languages=["Spanish"],
        )
        for i in range(2)
    ]
    curated = VirtualRssService._curate_rss_results(multilang, limit=4)
    assert len(curated) == 4
    assert sum("Spanish" in r.languages for r in curated) == 2
    assert sum("English" in r.languages for r in curated) == 2

    # 3. Sin TMDB_API_KEY, check_one_due_item pasa "Title (Year)" como query de respaldo
    settings = Settings(data_dir=tmp_path / "notmdb", testing=True, rss_enabled=True, tmdb_api_key=SecretStr(""))
    app = create_app(settings)
    with TestClient(app):
        await app.state.repository.sync_arr_watchlist(
            [
                WatchlistItem(
                    target_key="movie:tmdb:99999",
                    source="arr",
                    media_type="movie",
                    category="2000",
                    title="Primetime",
                    year="2026",
                    tmdb_id="99999",
                    released_at=now - 86400,
                    created_at=now - 86400,
                    next_check_at=now - 60,
                )
            ],
            {"movie"},
            now,
        )
        captured_queries: list[str | None] = []

        async def fake_has_hub():
            return True

        async def fake_search(query, *_args, **_kwargs):
            captured_queries.append(query)
            return []

        app.state.airdcpp.has_connected_hub = fake_has_hub
        app.state.search_service.search = fake_search
        checked, _ = await app.state.rss_service.check_one_due_item()
        assert checked is not None
        assert captured_queries == ["Primetime (2026)"]


async def test_rss_hardening_partial_sync_lock_passive_cutoff_and_zero_size_cache(tmp_path):
    import asyncio

    now = int(time.time())
    old_iso = (datetime.now(UTC) - timedelta(days=5)).isoformat().replace("+00:00", "Z")

    # 1. Fallo parcial de radarr4k NO debe purgar películas exclusivas de radarr4k en rss_watchlist
    settings = Settings(
        data_dir=tmp_path / "partial",
        testing=True,
        rss_enabled=True,
        music_enabled=True,
        rss_include_cutoff=True,
        rss_arr_instances=SecretStr(
            "radarr|http://radarr.local|K1,radarr4k|http://radarr4k.local|K2,"
            "sonarr|http://sonarr.local|K3,lidarr|http://lidarr.local|K4"
        ),
    )
    app = create_app(settings)
    with TestClient(app):
        rss = app.state.rss_service
        radarr4k_down = False

        async def fake_arr_get(url, _key, path):
            if "radarr4k" in url:
                if radarr4k_down:
                    raise httpx.ConnectError("radarr4k restarting")
                if path == "/api/v3/movie":
                    return [
                        {
                            "title": "Dune 4K Only",
                            "year": 2024,
                            "tmdbId": 400001,
                            "monitored": True,
                            "hasFile": False,
                            "isAvailable": True,
                            "status": "released",
                            "digitalRelease": old_iso,
                        }
                    ]
                return {"records": []}
            if "radarr.local" in url:
                if path == "/api/v3/movie":
                    return [
                        {
                            "title": "Movie 1080p",
                            "year": 2024,
                            "tmdbId": 100001,
                            "monitored": True,
                            "hasFile": False,
                            "isAvailable": True,
                            "status": "released",
                            "digitalRelease": old_iso,
                        }
                    ]
                return {"records": []}
            if "sonarr.local" in url:
                if path == "/api/v3/series":
                    return [{"id": 9, "title": "Severance", "year": 2022, "tvdbId": 371980, "seasons": []}]
                if "wanted/missing" in path:
                    return {"totalRecords": 0, "records": []}
                if "wanted/cutoff" in path:
                    return {
                        "totalRecords": 1,
                        "records": [
                            {"seriesId": 9, "seasonNumber": 1, "episodeNumber": 2, "monitored": True}
                        ],
                    }
            if "lidarr.local" in url:
                if "wanted/missing" in path:
                    return {"records": []}
                if "wanted/cutoff" in path:
                    return {
                        "records": [
                            {"title": "Discovery", "monitored": True, "artist": {"artistName": "Daft Punk"}}
                        ]
                    }
            return {}

        rss._arr_get = fake_arr_get
        # Sync completo inicial: 2 movies + 1 sonarr cutoff + 1 lidarr cutoff = 4
        total, removed = await rss.sync_arr_wanted()
        assert total == 4 and removed == 0
        assert await app.state.repository.get_watchlist_item("movie:tmdb:400001") is not None
        assert await app.state.repository.get_watchlist_item("tv:tvdb:371980:s01e02") is not None
        assert await app.state.repository.get_watchlist_item("music:daft punk:discovery") is not None

        # Ahora radarr4k cae temporalmente: NO debe borrarse movie:tmdb:400001
        radarr4k_down = True
        _, removed_partial = await rss.sync_arr_wanted()
        assert removed_partial == 0
        assert await app.state.repository.get_watchlist_item("movie:tmdb:400001") is not None

    # 2. Modo pasivo: ID sin texto no guarda key como title, omite fallback texto inmediato y borra al agarrar
    settings_p = Settings(data_dir=tmp_path / "passive", testing=True, rss_enabled=True, rss_max_searches_per_hour=1)
    app_p = create_app(settings_p)
    with TestClient(app_p) as client:
        rss_p = app_p.state.rss_service
        interactive_rel = SearchResult(
            release_id="e" * 40,
            name="Arrival (2016) 1080p BluRay SPANISH.mkv",
            size=9 * 1024**3,
            item_type="file",
            tth="TTHARRIVAL",
        )
        await app_p.state.repository.save_releases([interactive_rel])

        # Búsqueda por ID sin q -> title="" (nunca "movie:tmdb:329865")
        assert await rss_p.record_passive_search(
            media_type="movie",
            category="2000",
            query=None,
            tmdb_id="329865",
            release_ids=[interactive_rel.release_id],
        )
        wl = await app_p.state.repository.get_watchlist_item("movie:tmdb:329865")
        assert wl is not None and wl.title == ""

        # Fallback texto inmediato (sin resultados) tras búsqueda por ID -> omitido (sin duplicado)
        assert not await rss_p.record_passive_search(
            media_type="movie",
            category="2000",
            query="Arrival 2016",
            release_ids=[],
        )
        assert (await app_p.state.repository.rss_stats())["watchlist"] == 1

        # Al agarrar el release de la búsqueda interactiva -> borra la entrada pasiva aunque no esté en rss_items
        async def fake_dl(_rel):
            return "b-1"

        app_p.state.airdcpp.download = fake_dl
        resp = client.post(
            "/api/v2/torrents/add",
            data={"urls": f"magnet:?xt=urn:btih:{interactive_rel.release_id}", "category": "radarr"},
        )
        assert resp.status_code == 200
        assert (await app_p.state.repository.rss_stats())["watchlist"] == 0

        # Lock concurrente en check_one_due_item: con presupuesto=1/h, dos llamadas simultáneas solo ejecutan 1
        await app_p.state.repository.upsert_passive_watchlist(
            WatchlistItem(
                target_key="movie:tmdb:555",
                source="passive",
                media_type="movie",
                category="2000",
                title="",
                tmdb_id="555",
                next_check_at=now - 10,
                expires_at=now + 86400,
            ),
            now,
        )
        calls = 0
        seen_queries: list[str | None] = []

        async def fake_hub():
            return True

        async def slow_search(query, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            seen_queries.append(query)
            await asyncio.sleep(0.05)
            return []

        app_p.state.airdcpp.has_connected_hub = fake_hub
        app_p.state.search_service.search = slow_search
        (i1, _), (i2, _) = await asyncio.gather(rss_p.check_one_due_item(), rss_p.check_one_due_item())
        assert calls == 1
        assert seen_queries == [None]  # Nunca pasa "movie:tmdb:555" como query
        assert (i1 is None) != (i2 is None)

    # 3. inspected_folder_cache: folder_size == 0 con dirs > 0 (Issue #19) revalida a las 24h
    repo_c = Repository(tmp_path / "cache.db")
    await repo_c.initialize()
    await repo_c.save_cached_folder_inspection("CID1", "/Series/Show/", 2, 0, 0, 3, "invalid", None)
    hit_now, _, _ = await repo_c.get_cached_folder_inspection("CID1", "/Series/Show/", 2, 0, 0, 3)
    assert hit_now is True
    # Simular que pasaron 25h -> aunque el TTL general es 30d, size==0 caduca a las 24h
    async with repo_c._connect() as db:
        await db.execute("UPDATE inspected_folder_cache SET updated_at = updated_at - 90000")
        await db.commit()
    hit_expired, _, _ = await repo_c.get_cached_folder_inspection("CID1", "/Series/Show/", 2, 0, 0, 3)
    assert hit_expired is False

    # 4. Orden determinista en list_rss_items con empates de discovered_at y size + subcats en validation
    r_b = SearchResult(release_id="b" * 40, name="Film (2025) 1080p B.mkv", size=5 * 1024**3)
    r_a = SearchResult(release_id="a" * 40, name="Film (2025) 1080p A.mkv", size=5 * 1024**3)
    wl_t = WatchlistItem(target_key="movie:tmdb:77", source="arr", media_type="movie", category="2000", title="Film")
    await repo_c.record_rss_results(wl_t, [r_b, r_a], now)
    listed, total_l = await repo_c.list_rss_items("2000")
    assert total_l == 2
    assert [x.result.release_id for x in listed] == ["a" * 40, "b" * 40]

    # Validation item incluye subcategorías para pasar /indexer/test con cat=2045/5045/3040
    from app.utils.xml import feed_xml

    val = SearchResult(release_id="0" * 40, name="Validation", size=1, item_type="validation")
    xml_audio = feed_xml([val], "http://bridge", "K", "3040", None, None)
    assert 'name="category" value="3000"' in xml_audio
    assert 'name="category" value="3040"' in xml_audio
    assert 'name="category" value="3010"' in xml_audio


async def test_rss_anti_starvation_variant_rotation_multicat_tier_diversity_and_queue_skip(tmp_path):
    from app.services.rss import VirtualRssService

    now = int(time.time())
    repo = Repository(tmp_path / "adv.db")
    await repo.initialize()

    # 1. Anti-starvation: dos items ya revisados (check_count=1); el antiguo más vencido gana al reciente,
    #    pero un item nuevo (check_count=0) siempre pasa por delante de ambos.
    recent_checked = WatchlistItem(
        target_key="movie:tmdb:10",
        source="arr",
        media_type="movie",
        category="2000",
        title="Recent Movie",
        tmdb_id="10",
        released_at=now - 86400,
        created_at=now - 86400,
        next_check_at=now - 60,  # vencido hace 1 min
        check_count=1,
    )
    old_overdue = WatchlistItem(
        target_key="movie:tmdb:20",
        source="arr",
        media_type="movie",
        category="2000",
        title="Old Movie",
        tmdb_id="20",
        released_at=now - 400 * 86400,
        created_at=now - 400 * 86400,
        next_check_at=now - 5 * 86400,  # vencido hace 5 días
        check_count=1,
    )
    await repo.sync_arr_watchlist([recent_checked, old_overdue], {"movie"}, now)
    first_due = await repo.next_due_watchlist_item(now)
    assert first_due is not None and first_due.target_key == "movie:tmdb:20"

    # Añadir uno nunca revisado (check_count=0) -> debe tener prioridad sobre los ya revisados
    brand_new = WatchlistItem(
        target_key="movie:tmdb:30",
        source="arr",
        media_type="movie",
        category="2000",
        title="Brand New",
        tmdb_id="30",
        released_at=now - 3600,
        created_at=now,
        next_check_at=now - 10,
        check_count=0,
    )
    await repo.sync_arr_watchlist([recent_checked, old_overdue, brand_new], {"movie"}, now)
    first_due2 = await repo.next_due_watchlist_item(now)
    assert first_due2 is not None and first_due2.target_key == "movie:tmdb:30"

    # Cambio de RSS_MIN_MISSING_AGE_HOURS actualiza next_check_at para check_count=0 con released_at>0
    brand_new_updated = brand_new.model_copy(update={"next_check_at": now + 7200})
    await repo.sync_arr_watchlist([recent_checked, old_overdue, brand_new_updated], {"movie"}, now)
    stored_bn = await repo.get_watchlist_item("movie:tmdb:30")
    assert stored_bn is not None and stored_bn.next_check_at == now + 7200

    # 2. Rotación de variantes en RSS (check_count par -> SxxExx, impar -> SxEE) sin consultas extra
    settings = Settings(data_dir=tmp_path / "rot", testing=True, rss_enabled=True, rss_max_variants=2)
    app = create_app(settings)
    with TestClient(app) as client:
        seen_patterns: list[list[str]] = []

        async def fake_details(*_args, **_kwargs):
            return MediaMetadata(titles=["Bright Minds", "Astrid et Raphaëlle"], year="2020")

        async def fake_airdcpp_search(patterns, *_args, **_kwargs):
            seen_patterns.append(list(patterns))
            return []

        async def fake_has_hub():
            return True

        app.state.search_service.metadata.details = fake_details
        app.state.airdcpp.search = fake_airdcpp_search
        app.state.airdcpp.has_connected_hub = fake_has_hub

        ep_item = WatchlistItem(
            target_key="tv:tvdb:361330:s07e05",
            source="arr",
            media_type="tv",
            category="5000",
            title="Astrid: Murder in Paris",
            tvdb_id="361330",
            season=7,
            episode=5,
            released_at=now - 86400,
            created_at=now - 86400,
            next_check_at=now - 60,
            check_count=0,
        )
        await app.state.repository.sync_arr_watchlist([ep_item], {"tv"}, now)
        # Intento 0 (par): S07E05
        await app.state.rss_service.check_one_due_item(target_key=ep_item.target_key)
        # Intento 1 (impar): rota a 7x05!
        await app.state.rss_service.check_one_due_item(target_key=ep_item.target_key)
        flat = [p[0] for p in seen_patterns]
        assert any("S07E05" in p for p in flat[:2])
        assert any("7x05" in p for p in flat[2:4])

        # 3. Multi-categoría y t=search genérico en Torznab RSS (Prowlarr/agregadores)
        r_mov = SearchResult(release_id="1" * 40, name="Film (2025) 1080p WEB-DL SPANISH.mkv", size=5 * 1024**3)
        r_tv = SearchResult(release_id="2" * 40, name="Show (2025) S01E01 1080p WEB-DL SPANISH.mkv", size=2 * 1024**3)
        wl_m = WatchlistItem(target_key="movie:tmdb:1", source="arr", media_type="movie", category="2000", title="Film")
        wl_t = WatchlistItem(
            target_key="tv:tvdb:2:s01e01", source="arr", media_type="tv", category="5000", title="Show"
        )
        await app.state.repository.record_rss_results(wl_m, [r_mov], now)
        await app.state.repository.record_rss_results(wl_t, [r_tv], now)

        resp_all = client.get("/api?t=search")
        assert resp_all.status_code == 200
        assert "Film (2025)" in resp_all.text and "Show (2025)" in resp_all.text

        resp_multi = client.get("/api?t=search&cat=2000,5000")
        assert "Film (2025)" in resp_multi.text and "Show (2025)" in resp_multi.text

        resp_only_tv = client.get("/api?t=tvsearch&cat=5000")
        assert "Show (2025)" in resp_only_tv.text and "Film (2025)" not in resp_only_tv.text

    # 4. Diversidad de calidad (Remux/WEB-DL/mHD) + idioma en _curate_rss_results
    gib = 1024**3
    mixed = [
        SearchResult(
            release_id=f"m{i}" * 20,
            name=f"Matrix (1999) [1080p mHD v{i}] SPANISH.mkv",
            size=3 * gib,
            languages=["Spanish"],
        )
        for i in range(5)
    ] + [
        SearchResult(
            release_id="r" * 40,
            name="Matrix (1999) [BDRemux 1080p] SPANISH.mkv",
            size=32 * gib,
            languages=["Spanish"],
        ),
        SearchResult(
            release_id="w" * 40,
            name="Matrix (1999) [WEB-DL 1080p] SPANISH.mkv",
            size=8 * gib,
            languages=["Spanish"],
        ),
        SearchResult(
            release_id="e" * 40,
            name="Matrix (1999) [WEB-DL 1080p] ENG.mkv",
            size=9 * gib,
            languages=["English"],
        ),
    ]
    curated = VirtualRssService._curate_rss_results(mixed, limit=4)
    names = [r.name for r in curated]
    assert len(curated) == 4
    assert any("BDRemux" in n for n in names)
    assert any("WEB-DL 1080p] SPANISH" in n for n in names)
    assert any("ENG" in n for n in names)

    # 5. Omitir descargas activas en cola de *arr (pero NO omitir descargas atascadas con warning)
    old_iso = (datetime.now(UTC) - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    settings_q = Settings(
        data_dir=tmp_path / "qskip",
        testing=True,
        rss_enabled=True,
        rss_arr_instances=SecretStr("radarr|http://radarr.local|K1"),
    )
    app_q = create_app(settings_q)
    with TestClient(app_q):
        rss_q = app_q.state.rss_service

        async def fake_q_get(_url, _key, path):
            if path == "/api/v3/movie":
                return [
                    {
                        "id": 1,
                        "title": "Active Download",
                        "year": 2026,
                        "tmdbId": 101,
                        "monitored": True,
                        "hasFile": False,
                        "isAvailable": True,
                        "status": "released",
                        "digitalRelease": old_iso,
                    },
                    {
                        "id": 2,
                        "title": "Stuck Warning Download",
                        "year": 2026,
                        "tmdbId": 102,
                        "monitored": True,
                        "hasFile": False,
                        "isAvailable": True,
                        "status": "released",
                        "digitalRelease": old_iso,
                    },
                ]
            if "/queue" in path:
                return {
                    "records": [
                        {"movieId": 1, "status": "downloading", "trackedDownloadStatus": "ok"},
                        {"movieId": 2, "status": "downloading", "trackedDownloadStatus": "warning"},
                    ]
                }
            return {}

        rss_q._arr_get = fake_q_get
        total_q, _ = await rss_q.sync_arr_wanted()
        assert total_q == 1
        assert await app_q.state.repository.get_watchlist_item("movie:tmdb:101") is None
        assert await app_q.state.repository.get_watchlist_item("movie:tmdb:102") is not None


async def test_rss_dead_peer_source_refresh_continuing_season_and_passive_cap(tmp_path):
    now = int(time.time())
    repo = Repository(tmp_path / "hardening.db")
    await repo.initialize()

    # 1. Cross-peer dedup refresca source_cid/source_path al peer online sin cambiar guid ni discovered_at
    wl = WatchlistItem(
        target_key="tv:tvdb:81189:s02",
        source="arr",
        media_type="tv",
        category="5000",
        title="Breaking Bad",
        tvdb_id="81189",
        season=2,
    )
    peer_dead = SearchResult(
        release_id="1" * 40,
        name="Breaking Bad (2008) S02 2160p WEB-DL SPANISH",
        size=40 * 1024**3,
        item_type="bundle",
        source_cid="CID_DEAD",
        source_hub_url="adcs://hub:1234",
        source_path="/Series/BB/S02/",
        download_via_filelist=True,
    )
    peer_live = SearchResult(
        release_id="2" * 40,
        name="Breaking Bad (2008) S02 2160p WEB-DL SPANISH",
        size=40 * 1024**3 + 1024**2,
        item_type="bundle",
        source_cid="CID_LIVE",
        source_hub_url="adcs://hub:1234",
        source_path="/TV/Breaking Bad/Season 2/",
        download_via_filelist=True,
    )
    assert await repo.record_rss_results(wl, [peer_dead], now - 3600) == 1
    assert await repo.record_rss_results(wl, [peer_live], now) == 0
    refreshed = await repo.get_release("1" * 40)
    assert refreshed is not None
    assert refreshed.source_cid == "CID_LIVE"
    assert refreshed.source_path == "/TV/Breaking Bad/Season 2/"
    feed_items, total = await repo.list_rss_items(["5000"])
    assert total == 1
    assert feed_items[0].discovered_at == now - 3600  # pubDate inmutable

    # 2. Tope blando en watchlist pasiva (evita crecimiento ilimitado)
    for i in range(5):
        await repo.upsert_passive_watchlist(
            WatchlistItem(
                target_key=f"movie:tmdb:{i}",
                source="passive",
                media_type="movie",
                category="2000",
                title=f"M{i}",
                tmdb_id=str(i),
                created_at=now + i,
                last_seen_at=now + i,
                next_check_at=now + 3600,
                expires_at=now + 86400,
            ),
            now + i,
            max_passive=3,
        )
    assert (await repo.rss_stats())["watchlist"] == 3
    assert await repo.get_watchlist_item("movie:tmdb:0") is None
    assert await repo.get_watchlist_item("movie:tmdb:4") is not None

    # 3. Serie continuing con epCount==totalEp pero emisión reciente (<14d) o nextAiring:
    #    NO agrupa en season pack (sigue buscando episodios sueltos).
    recent_iso = (datetime.now(UTC) - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    settings_s = Settings(
        data_dir=tmp_path / "sonarr_cont",
        testing=True,
        rss_enabled=True,
        rss_arr_instances=SecretStr("sonarr|http://sonarr.local|KS"),
    )
    app_s = create_app(settings_s)
    with TestClient(app_s):
        rss_s = app_s.state.rss_service

        async def fake_s_get(_url, _key, path):
            if path == "/api/v3/series":
                return [
                    {
                        "id": 50,
                        "title": "New Anime",
                        "year": 2026,
                        "tvdbId": 505050,
                        "status": "continuing",
                        "seasons": [
                            {
                                "seasonNumber": 1,
                                "statistics": {
                                    "episodeCount": 4,
                                    "totalEpisodeCount": 4,
                                    "previousAiring": recent_iso,
                                },
                            }
                        ],
                    }
                ]
            if "/wanted/missing" in path:
                return {
                    "totalRecords": 4,
                    "records": [
                        {
                            "id": 100 + ep,
                            "seriesId": 50,
                            "seasonNumber": 1,
                            "episodeNumber": ep,
                            "monitored": True,
                            "hasFile": False,
                            "airDateUtc": recent_iso,
                        }
                        for ep in (1, 2, 3, 4)
                    ],
                }
            return {"records": []}

        rss_s._arr_get = fake_s_get
        total_s, _ = await rss_s.sync_arr_wanted()
        assert total_s == 4  # 4 episodios individuales, NO 1 season pack prematuro
        assert await app_s.state.repository.get_watchlist_item("tv:tvdb:505050:s01") is None
        assert await app_s.state.repository.get_watchlist_item("tv:tvdb:505050:s01e04") is not None


async def test_rss_control_endpoints_auth_and_disabled_mode(tmp_path):
    # 1. Con autenticación activa y RSS activado: sin apikey -> 401; con apikey válida -> 200
    settings_auth = Settings(
        data_dir=tmp_path / "auth",
        testing=False,
        allow_insecure=False,
        airdcpp_user="u",
        airdcpp_pass=SecretStr("p"),
        bridge_api_key=SecretStr("secret-rss-key"),
        bridge_username="arr",
        bridge_password=SecretStr("arrpass"),
        rss_enabled=True,
    )
    app_auth = create_app(settings_auth)
    with TestClient(app_auth) as client:
        assert client.post("/rss/sync").status_code == 401
        assert client.post("/rss/sync?apikey=wrong").status_code == 401
        assert client.post("/rss/check").status_code == 401

        ok_sync = client.post("/rss/sync?apikey=secret-rss-key")
        assert ok_sync.status_code == 200
        assert ok_sync.json() == {"enabled": True, "targets": 0, "removed": 0}

        async def no_hub():
            return False

        app_auth.state.airdcpp.has_connected_hub = no_hub
        ok_check = client.post("/rss/check?apikey=secret-rss-key")
        assert ok_check.status_code == 200
        assert ok_check.json() == {"enabled": True, "checked": None, "new_hits": 0}

        # /health/rss es público y no expone URLs ni claves
        health = client.get("/health/rss")
        assert health.status_code == 200
        assert "secret-rss-key" not in health.text
        assert health.json()["enabled"] is True

    # 2. Con RSS desactivado: responde enabled=False limpiamente
    settings_off = Settings(data_dir=tmp_path / "off", testing=True, rss_enabled=False)
    app_off = create_app(settings_off)
    with TestClient(app_off) as client_off:
        assert client_off.post("/rss/sync").json() == {"enabled": False, "targets": 0, "removed": 0}
        assert client_off.post("/rss/check").json() == {"enabled": False, "checked": None, "new_hits": 0}
