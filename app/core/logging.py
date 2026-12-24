import logging
import sys

_LOGGER_LABELS = {
    "app": "bridge",
    "app.main": "bridge",
    "app.services.search": "search",
    "app.services.music": "music",
    "app.services.airdcpp": "airdcpp",
    "app.services.metadata": "meta",
    "app.services.rss": "rss",
    "app.routers.qbittorrent": "qbit",
    "app.routers.torznab": "torznab",
    "app.routers.general": "http",
    "uvicorn": "uvicorn",
    "uvicorn.error": "uvicorn",
}

_LEVEL_LABELS = {
    "WARNING": "WARN",
    "CRITICAL": "CRIT",
}


class BridgeFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__(datefmt="%Y-%m-%d %H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, self.datefmt)
        level = _LEVEL_LABELS.get(record.levelname, record.levelname)
        component = _LOGGER_LABELS.get(record.name) or record.name.rsplit(".", maxsplit=1)[-1]
        message = record.getMessage()
        line = f"{timestamp} {level:<5} [{component}] {message}"
        if record.exc_info:
            line = f"{line}\n{self.formatException(record.exc_info)}"
        if record.stack_info:
            line = f"{line}\n{self.formatStack(record.stack_info)}"
        return line


def format_size(num_bytes: int | float | None) -> str:
    size = float(num_bytes or 0)
    if size < 0:
        size = 0.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return "0 B"


def setup_logging(level: str = "INFO") -> None:
    resolved_level = getattr(logging, level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(BridgeFormatter())
    logging.basicConfig(level=resolved_level, handlers=[handler], force=True)

    # Unificar el formato de uvicorn.error y silenciar clientes HTTP / access log ruidosos.
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_error.handlers.clear()
    uvicorn_error.propagate = True

    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
