import logging

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import Settings
from app.core.logging import BridgeFormatter, format_size, setup_logging
from app.main import create_app
from app.models import SearchResult
from app.services.metadata import MediaMetadata


def test_format_size_human_readable():
    assert format_size(0) == "0 B"
    assert format_size(512) == "512 B"
    assert format_size(1536) == "1.50 KB"
    assert format_size(250 * 1024 * 1024) == "250.00 MB"
    assert format_size(4 * 1024**3 + 128 * 1024**2) == "4.12 GB"
    assert format_size(-10) == "0 B"


def test_bridge_formatter_uses_short_component_and_level():
    formatter = BridgeFormatter()
    record = logging.LogRecord(
        name="app.services.search",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Prueba %s",
        args=("ok",),
        exc_info=None,
    )
    rendered = formatter.format(record)
    assert "WARN  [search] Prueba ok" in rendered
    assert "level=" not in rendered


def test_setup_logging_unifies_uvicorn_and_silences_noisy_clients():
    setup_logging("INFO")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    assert logging.getLogger("uvicorn.access").level == logging.WARNING
    assert logging.getLogger("aiosqlite").level == logging.WARNING
    uvicorn_err = logging.getLogger("uvicorn.error")
    assert uvicorn_err.propagate is True
    assert uvicorn_err.handlers == []


def test_polling_and_healthchecks_silent_at_info(tmp_path, caplog):
    settings = Settings(
        data_dir=tmp_path,
        airdcpp_user="u",
        airdcpp_pass=SecretStr("p"),
        bridge_api_key=SecretStr("secret-api-key"),
        bridge_username="admin",
        bridge_password=SecretStr("secret-password"),
        allow_insecure=False,
        testing=False,
        log_level="INFO",
    )
    app = create_app(settings)
    logging.getLogger().addHandler(caplog.handler)
    with TestClient(app) as client:

        async def fake_bundles():
            return []

        app.state.airdcpp.bundles = fake_bundles

        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert client.get("/health/live").status_code == 200
            # Sonda habitual de *arr con sesión caducada antes de reloguearse: 403 esperado sin warning.
            assert client.get("/api/v2/app/webapiVersion").status_code == 403
            assert client.post(
                "/api/v2/auth/login",
                data={"username": "admin", "password": "secret-password"},
            ).text == "Ok."
            assert client.get("/api/v2/app/webapiVersion").status_code == 200
            assert client.get("/api/v2/app/preferences").status_code == 200
            assert client.get("/api/v2/torrents/info").status_code == 200
            assert client.get("/api?t=caps&apikey=secret-api-key").status_code == 200

        # Ninguna de las llamadas rutinarias de polling/healthcheck debe generar ruido en INFO.
        assert caplog.records == []


def test_auth_errors_and_invalid_requests_logged_without_secrets(tmp_path, caplog):
    settings = Settings(
        data_dir=tmp_path,
        airdcpp_user="u",
        airdcpp_pass=SecretStr("p"),
        bridge_api_key=SecretStr("super-secret-key"),
        bridge_username="admin",
        bridge_password=SecretStr("super-secret-password"),
        allow_insecure=False,
        testing=False,
        log_level="INFO",
    )
    app = create_app(settings)
    logging.getLogger().addHandler(caplog.handler)
    with TestClient(app) as client:
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert client.get("/api?t=movie&q=Matrix&apikey=wrong-key").status_code == 401
            assert client.post(
                "/api/v2/auth/login",
                data={"username": "admin", "password": "bad-password"},
            ).text == "Fails."
            assert client.get("/api/v2/torrents/info").status_code == 403

        messages = [rec.getMessage() for rec in caplog.records]
        assert any("API key inválida" in m for m in messages)
        assert any("Login qBittorrent rechazado" in m for m in messages)
        assert any("HTTP 403 GET /api/v2/torrents/info" in m for m in messages)
        # Nunca filtrar credenciales ni API keys en el log.
        full_log = "\n".join(messages)
        assert "super-secret-key" not in full_log
        assert "super-secret-password" not in full_log
        assert "bad-password" not in full_log


def test_search_and_download_lifecycle_log_concise_info(tmp_path, caplog):
    settings = Settings(data_dir=tmp_path, testing=True, log_level="INFO")
    app = create_app(settings)
    logging.getLogger().addHandler(caplog.handler)
    with TestClient(app) as client:

        async def fake_details(*_args, **_kwargs):
            return MediaMetadata(titles=["Matrix"], year="1999", canonical_title="Matrix")

        async def fake_search(*_args, **_kwargs):
            return [
                SearchResult(
                    release_id="a" * 40,
                    name="Matrix (1999) 1080p BluRay.mkv",
                    size=8 * 1024**3,
                    item_type="file",
                    tth="TTHMATRIX",
                )
            ]

        async def fake_download(_release):
            return "bundle-42"

        bundle_state = {"completed": False, "downloaded": 0}

        async def fake_bundles():
            return [
                {
                    "id": "bundle-42",
                    "name": "Matrix (1999) 1080p BluRay.mkv",
                    "size": 8 * 1024**3,
                    "downloaded_bytes": bundle_state["downloaded"],
                    "speed": 0,
                    "seconds_left": 0,
                    "status": {"completed": bundle_state["completed"]},
                }
            ]

        async def fake_remove(_bundle_id, _delete_files):
            return None

        app.state.search_service.metadata.details = fake_details
        app.state.airdcpp.search = fake_search
        app.state.airdcpp.download = fake_download
        app.state.airdcpp.bundles = fake_bundles
        app.state.airdcpp.remove_bundle = fake_remove

        caplog.clear()
        with caplog.at_level(logging.INFO):
            # 1. Búsqueda real -> 1 línea resumen en INFO (sin líneas de variante/filtro/dedup).
            resp1 = client.get("/api?t=movie&q=Matrix")
            assert resp1.status_code == 200
            # 2. Segunda búsqueda igual -> servida de caché en INFO.
            resp2 = client.get("/api?t=movie&q=Matrix")
            assert resp2.status_code == 200
            # 3. Inicio de descarga -> log INFO con categoría, nombre, tamaño y bundle.
            resp3 = client.post(
                "/api/v2/torrents/add",
                data={"urls": f"magnet:?xt=urn:btih:{'a' * 40}", "category": "radarr"},
            )
            assert resp3.status_code == 200
            # 4. Polling mientras descarga -> silencio en INFO.
            assert client.get("/api/v2/torrents/info").status_code == 200
            # 5. Transición a completada -> 1 único log INFO.
            bundle_state["completed"] = True
            bundle_state["downloaded"] = 8 * 1024**3
            assert client.get("/api/v2/torrents/info").status_code == 200
            # 6. Polling posterior ya completada -> silencio en INFO (no se repite).
            assert client.get("/api/v2/torrents/info").status_code == 200
            # 7. Eliminación -> log INFO con nombre y delete_files.
            assert (
                client.post("/api/v2/torrents/delete", data={"hashes": "a" * 40, "deleteFiles": "false"}).status_code
                == 200
            )

        messages = [rec.getMessage() for rec in caplog.records]
        assert len(messages) == 5, f"Se esperaban exactamente 5 líneas INFO, llegaron: {messages}"
        assert "Búsqueda Película 'Matrix' (1999) -> 1 resultado (" in messages[0]
        assert "variantes," in messages[0]
        assert "Búsqueda Película 'Matrix' (1999) -> 1 resultado (caché," in messages[1]
        assert (
            "Descarga iniciada | cat=radarr | 'Matrix (1999) 1080p BluRay.mkv' (8.00 GB) | bundle=bundle-42"
            in messages[2]
        )
        assert "Descarga completada | cat=radarr | 'Matrix (1999) 1080p BluRay.mkv' (8.00 GB)" in messages[3]
        assert "Descarga eliminada | cat=radarr | 'Matrix (1999) 1080p BluRay.mkv' (delete_files=False)" in messages[4]


@pytest.mark.parametrize("level", ["DEBUG"])
def test_search_details_visible_at_debug(tmp_path, caplog, level):
    settings = Settings(data_dir=tmp_path, testing=True, log_level=level)
    app = create_app(settings)
    logging.getLogger().addHandler(caplog.handler)
    with TestClient(app) as client:

        async def fake_details(*_args, **_kwargs):
            return MediaMetadata(titles=["Matrix"], year="1999", canonical_title="Matrix")

        async def fake_search(*_args, **_kwargs):
            return [
                SearchResult(
                    release_id="b" * 40,
                    name="Matrix (1999) 1080p BluRay.mkv",
                    size=8 * 1024**3,
                    item_type="file",
                    tth="TTHMATRIX2",
                )
            ]

        app.state.search_service.metadata.details = fake_details
        app.state.airdcpp.search = fake_search

        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert client.get("/api?t=movie&q=Matrix").status_code == 200

        debug_msgs = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.DEBUG]
        assert any("Filtro de relevancia:" in m for m in debug_msgs)
        assert any("Variante 1/" in m for m in debug_msgs)
        assert any("Deduplicacion semantica:" in m for m in debug_msgs)
        assert any("HTTP 200 GET /api" in m for m in debug_msgs)
