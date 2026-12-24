import json
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    airdcpp_url: str = "http://localhost:5600"
    airdcpp_user: str = ""
    airdcpp_pass: SecretStr = SecretStr("")

    bridge_api_key: SecretStr = SecretStr("")
    bridge_username: str = ""
    bridge_password: SecretStr = SecretStr("")
    allow_insecure: bool = False

    tmdb_api_key: SecretStr = SecretStr("")
    data_dir: Path = Path("/app/data")
    save_path: str = "/downloads"
    download_categories: str = "radarr,sonarr,radarr4k,sonarr4k"
    public_url: str = ""
    airdcpp_web_url: str = ""
    completed_ratio: float = Field(default=1.5, ge=0)
    completed_seeding: bool = False
    allow_file_delete: bool = False

    search_timeout: float = Field(default=10.0, ge=2.0, le=60.0)
    download_search_timeout: float = Field(default=30.0, ge=2.0, le=120.0)
    search_poll_interval: float = Field(default=1.0, ge=0.1, le=10.0)
    search_stable_cycles: int = Field(default=2, ge=1, le=10)
    search_max_results: int = Field(default=1000, ge=1, le=5000)
    search_cache_ttl: int = Field(default=300, ge=0, le=86400)
    search_negative_cache_ttl: int = Field(default=30, ge=0, le=3600)
    search_cache_size: int = Field(default=256, ge=1, le=10000)
    search_min_accepted_results: int = Field(default=5, ge=1, le=100)
    search_max_variants: int = Field(default=4, ge=1, le=20)
    airdcpp_max_active_searches: int = Field(default=1, ge=1, le=8)
    season_inspect_max: int = Field(default=10, ge=0, le=200)
    season_inspect_timeout: float = Field(default=5.0, ge=1.0, le=120.0)
    season_inspect_concurrency: int = Field(default=3, ge=1, le=16)
    music_enabled: bool = False
    music_inspect_max: int = Field(default=5, ge=0, le=50)
    rss_enabled: bool = False
    rss_arr_instances: SecretStr = SecretStr("")
    rss_search_interval: int = Field(default=600, ge=60, le=86400)
    rss_max_searches_per_hour: int = Field(default=6, ge=1, le=60)
    rss_max_searches_per_day: int = Field(default=60, ge=1, le=500)
    rss_max_variants: int = Field(default=2, ge=1, le=4)
    rss_season_inspect_max: int = Field(default=3, ge=0, le=20)
    rss_min_missing_age_hours: float = Field(default=12.0, ge=0.0, le=720.0)
    rss_retention_days: int = Field(default=14, ge=1, le=90)
    rss_watchlist_ttl_days: int = Field(default=30, ge=1, le=180)
    rss_sync_interval: int = Field(default=1800, ge=120, le=86400)
    rss_include_cutoff: bool = False
    log_level: str = "INFO"
    testing: bool = False

    @field_validator("airdcpp_url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("public_url", "airdcpp_web_url")
    @classmethod
    def normalize_public_urls(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("save_path")
    @classmethod
    def normalize_path(cls, value: str) -> str:
        value = value.replace("\\", "/")
        return value.rstrip("/") or "/"

    @field_validator("download_categories")
    @classmethod
    def normalize_categories(cls, value: str) -> str:
        categories = []
        for raw in value.split(","):
            category = raw.strip().lower()
            if not category or category in categories:
                continue
            if not category.replace("-", "").replace("_", "").isalnum():
                raise ValueError("DOWNLOAD_CATEGORIES contiene una categoría no válida")
            categories.append(category)
        if not categories:
            raise ValueError("DOWNLOAD_CATEGORIES debe incluir al menos una categoría")
        return ",".join(categories)

    @property
    def categories(self) -> tuple[str, ...]:
        return tuple(self.download_categories.split(","))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bridge.db"

    def parsed_arr_instances(self) -> list[tuple[str, str, str, str]]:
        """Devuelve lista de (nombre, tipo, url, api_key) para instancias Radarr/Sonarr/Lidarr."""
        raw = self.rss_arr_instances.get_secret_value().strip()
        if not raw:
            return []
        entries: list[tuple[str, str, str]] = []
        if raw.startswith("["):
            parsed = json.loads(raw)
            if not isinstance(parsed, list):
                raise ValueError("RSS_ARR_INSTANCES JSON debe ser una lista")
            for item in parsed:
                if not isinstance(item, dict):
                    raise ValueError("Cada entrada de RSS_ARR_INSTANCES debe ser un objeto")
                name = str(item.get("name") or item.get("type") or "").strip()
                url = str(item.get("url") or "").strip().rstrip("/")
                api_key = str(item.get("api_key") or "").strip()
                entries.append((name, url, api_key))
        else:
            for chunk in raw.split(","):
                part = chunk.strip()
                if not part:
                    continue
                pieces = [p.strip() for p in part.split("|", maxsplit=2)]
                if len(pieces) != 3:
                    raise ValueError(
                        "Formato inválido en RSS_ARR_INSTANCES: usa 'tipo|url|apikey' separados por comas"
                    )
                entries.append((pieces[0], pieces[1].rstrip("/"), pieces[2]))
        result: list[tuple[str, str, str, str]] = []
        for name, url, api_key in entries:
            low = name.lower()
            if low.startswith("radarr"):
                kind = "radarr"
            elif low.startswith("sonarr"):
                kind = "sonarr"
            elif low.startswith("lidarr"):
                kind = "lidarr"
            else:
                raise ValueError(f"Tipo de instancia *arr no soportado en RSS_ARR_INSTANCES: {name!r}")
            if not url or not api_key:
                raise ValueError(f"Instancia *arr {name!r} requiere url y api_key")
            result.append((name, kind, url, api_key))
        return result

    def validate_runtime(self) -> None:
        if self.testing:
            return
        missing = []
        if not self.airdcpp_user:
            missing.append("AIRDCPP_USER")
        if not self.airdcpp_pass.get_secret_value():
            missing.append("AIRDCPP_PASS")
        if not self.allow_insecure:
            if not self.bridge_api_key.get_secret_value():
                missing.append("BRIDGE_API_KEY")
            if not self.bridge_username:
                missing.append("BRIDGE_USERNAME")
            if not self.bridge_password.get_secret_value():
                missing.append("BRIDGE_PASSWORD")
        if missing:
            raise ValueError("Faltan variables obligatorias: " + ", ".join(missing))
        if self.rss_enabled:
            self.parsed_arr_instances()


@lru_cache
def get_settings() -> Settings:
    return Settings()
