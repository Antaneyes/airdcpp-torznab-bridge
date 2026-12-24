import logging
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request

from app import __version__
from app.config import Settings, get_settings
from app.core.logging import setup_logging
from app.core.security import SessionStore
from app.routers import general, qbittorrent, torznab
from app.services.airdcpp import AirDCClient
from app.services.cache import AsyncTTLCache
from app.services.database import Repository
from app.services.metadata import MetadataClient
from app.services.music import MusicSearchService
from app.services.rss import VirtualRssService
from app.services.search import SearchService

_QBIT_AUTH_PROBE_PATHS = frozenset(
    {
        "/api/v2/app/version",
        "/api/v2/app/webapiVersion",
        "/api/v2/app/webApiVersion",
        "/api/v2/app/preferences",
    }
)


def create_app(settings: Settings | None = None) -> FastAPI:
    configured = settings or get_settings()
    setup_logging(configured.log_level)
    logger = logging.getLogger("app")

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        configured.validate_runtime()
        repository = Repository(configured.db_path)
        await repository.initialize()
        timeout = httpx.Timeout(max(configured.search_timeout, configured.download_search_timeout) + 5, connect=5)
        http = httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)
        airdcpp = AirDCClient(http, configured, repository)
        metadata = MetadataClient(http, configured.tmdb_api_key.get_secret_value())
        cache = AsyncTTLCache(
            configured.search_cache_ttl, configured.search_negative_cache_ttl, configured.search_cache_size
        )
        search_service = SearchService(airdcpp, metadata, repository, cache, configured)
        music_service = MusicSearchService(airdcpp, repository, cache, configured)
        rss_service = VirtualRssService(http, airdcpp, search_service, music_service, repository, configured)
        application.state.settings = configured
        application.state.repository = repository
        application.state.sessions = SessionStore()
        application.state.airdcpp = airdcpp
        application.state.search_cache = cache
        application.state.search_service = search_service
        application.state.music_service = music_service
        application.state.rss_service = rss_service
        logger.info(
            "AirDC++ Bridge v%s iniciado | airdcpp=%s save_path=%s categorias=%s musica=%s rss=%s tmdb=%s log_level=%s",
            __version__,
            configured.airdcpp_url,
            configured.save_path,
            configured.download_categories,
            "on" if configured.music_enabled else "off",
            "on" if configured.rss_enabled else "off",
            "on" if configured.tmdb_api_key.get_secret_value() else "off",
            configured.log_level.upper(),
        )
        rss_service.start()
        try:
            yield
        finally:
            await rss_service.stop()
            await cache.close()
            await http.aclose()
            logger.info("AirDC++ Bridge detenido")

    application = FastAPI(
        title="AirDC++ Torznab/qBittorrent Bridge",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def request_context(request: Request, call_next):
        started = time.monotonic()
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "HTTP 500 %s %s [req=%s] error no controlado",
                request.method,
                request.url.path,
                request_id,
            )
            raise
        response.headers["X-Request-ID"] = request_id
        duration_ms = (time.monotonic() - started) * 1000
        status = response.status_code
        path = request.url.path
        if status == 400 or (status == 403 and path not in _QBIT_AUTH_PROBE_PATHS):
            logger.warning("HTTP %s %s %s (%.1fms) [req=%s]", status, request.method, path, duration_ms, request_id)
        else:
            logger.debug("HTTP %s %s %s (%.1fms) [req=%s]", status, request.method, path, duration_ms, request_id)
        return response

    application.include_router(general.router)
    application.include_router(torznab.router)
    application.include_router(qbittorrent.router)
    return application


app = create_app()
