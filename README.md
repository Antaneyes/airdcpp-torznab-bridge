# AirDC++ Torznab Bridge

[![CI](https://github.com/Antaneyes/airdcpp-torznab-bridge/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/Antaneyes/airdcpp-torznab-bridge/actions/workflows/docker-publish.yml)
[![Release](https://img.shields.io/github/v/release/Antaneyes/airdcpp-torznab-bridge)](https://github.com/Antaneyes/airdcpp-torznab-bridge/releases)
[![License](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)

An adapter that lets Radarr, Sonarr and (optionally) Lidarr search AirDC++ hubs through Torznab and use AirDC++ as a qBittorrent-compatible download client.

> Keep this bridge on a trusted network and do not expose it directly to the Internet.

**[Guía completa en español](docs/es/README.md)** · **[Virtual RSS guide](docs/RSS.md)** · **[Upgrade from v1](UPGRADING.md)** · **[Changelog](CHANGELOG.md)**

## What it does

- Movie, episode and season searches through Torznab.
- Optional album/artist searches for Lidarr (`MUSIC_ENABLED=true`).
- Optional hub-safe **Virtual Torznab RSS** (`RSS_ENABLED=true`) synced with Radarr/Sonarr/Lidarr Wanted lists (or passive Zero-Config mode) with persistent hourly/daily budgets, backoff and folder caching.
- Exact title/year and external ID (`tmdb`/`tvdb`/`imdb`) matching with TMDB, TVMaze and Sonarr SkyHook metadata.
- Arr-friendly Torznab title, season (`T1`/`Temporada 1` → `S01`), quality and language normalisation while keeping the original hub name for AirDC++ downloads.
- Spanish, English, dual and multi-language hints without guessing when metadata is absent.
- Deep season folder detection, messy/mixed-season sanitisation and selective downloads when several seasons share one folder.
- Real AirDC++ dates, result sizes and availability.
- qBittorrent API compatibility for Radarr/Sonarr queue tracking and imports.
- Configurable categories for multiple Arr instances.
- SQLite persistence, v1 JSON import, caching and global search throttling.
- Optional links from Arr results to the matching AirDC++ folder.
- Hardened, non-root Docker image for `linux/amd64` and `linux/arm64`.

## Requirements

- A running AirDC++ Web Client with its Web API reachable from the bridge.
- Docker Engine with Docker Compose v2.
- Radarr and/or Sonarr with access to the bridge address.
- A TMDB API key is optional but strongly recommended for translated and alternate titles.

The AirDC++ user needs permission to view hubs, search, browse file lists, manage the queue and start downloads.

## Quick start

Download `docker-compose.yml` and `.env.example`, then run:

```bash
cp .env.example .env
# Edit .env and replace every change-me value.
docker compose up -d
docker compose ps
curl http://localhost:8001/health/ready
```

The compose file uses `ghcr.io/antaneyes/airdcpp-torznab-bridge:latest`. Pin `BRIDGE_IMAGE_TAG=2.2.4` in `.env` for fully reproducible upgrades.

If AirDC++ is another container on the same Docker network, set `AIRDCPP_URL=http://airdcpp:5600` and attach the bridge to that network. If AirDC++ publishes port 5600 on the Docker host, the default `http://host.docker.internal:5600` works with the included `extra_hosts` entry.

## Radarr and Sonarr

Add a **Torznab** indexer:

| Setting | Radarr | Sonarr |
| --- | --- | --- |
| URL | `http://bridge-host:8001/torznab` | `http://bridge-host:8001/torznab` |
| API key | `BRIDGE_API_KEY` | `BRIDGE_API_KEY` |
| Categories | Movies / `2000` | TV / `5000` |

Add a **qBittorrent** download client:

- Host and port: the bridge address and `8001`.
- Username/password: `BRIDGE_USERNAME` and `BRIDGE_PASSWORD`.
- Category: `radarr` or `sonarr` by default; it must exist in `DOWNLOAD_CATEGORIES`.
- Disable sequential download and first/last-piece prioritization.

When Arr sees a different download path than AirDC++, add a Remote Path Mapping whose host exactly matches the download client host, whose remote path is `SAVE_PATH`, and whose local path is the same directory as mounted in Arr.

## Lidarr (optional, `MUSIC_ENABLED=true`)

Music support is disabled by default. When enabled, the caps advertise `music-search` (`q,artist,album`) and the Audio categories `3000`, `3010` and `3040`.

- Add a **Torznab** indexer with the same URL and API key, categories Audio / `3000`, `3010`, `3040`.
- Add the **qBittorrent** download client with category `lidarr`, and add `lidarr` to `DOWNLOAD_CATEGORIES`.

How results are found and named:

- Only folders are searched (an album is a folder): first `artist album`, then `album` alone when the title is not too generic.
- The album must appear in the folder name as whole words (`Ten` does not match `Ten Summoner's Tales`; in `Metallica - Load` the album is `Load`). The artist must be in the folder name or in a parent folder (`/Music/Artist/1991 - Album/`). Videos, discographies (when an album was requested) and folders under 5 MB are discarded.
- When the folder name does not state the codec, the bridge browses that folder's partial file list (up to `MUSIC_INSPECT_MAX` folders) to count tracks and detect the dominant codec.
- Each result gets a Lidarr-friendly name, e.g. `/Music/Metallica/1991 - Metallica/` becomes `Metallica - Metallica (1991) [FLAC]`. The exact folder is downloaded from the user that shares it.
- AirDC++ file lists do not include bitrates, so an MP3 folder is labelled `[MP3]` and Lidarr reports it as *Unknown* quality unless the folder name states the bitrate (`320`, `V0`...). FLAC and other lossless codecs are recognised.

If containers share a Docker network, use the service name and internal port instead: `airdcpp-bridge:8000`. `PUBLIC_URL` must still be an address that Radarr/Sonarr can reach when downloading an indexer result.

## Virtual RSS (optional, `RSS_ENABLED=true`)

Disabled by default. When enabled, a slow background worker checks wanted/missing titles from your `*arr` instances (or passively remembers ungrabbed searches when `RSS_ARR_INSTANCES` is empty) and publishes discoveries to the standard Torznab RSS feed so Radarr, Sonarr and Lidarr can grab them automatically during native **RSS Sync**.

- Strictly hub-safe: persistent hourly/daily search budgets (`6/h`, `60/day` by default), random jitter, exponential backoff, interactive search priority, `inCinemas`/grace-period delays (`12 h` by default so primary indexers get first dibs), and persistent season-folder caching.
- Enable **RSS** on the `AirDC++ Bridge` Torznab indexer in each `*arr` app and inspect live status via `GET /health/rss`.
- See **[docs/RSS.md](docs/RSS.md)** ([español](docs/es/RSS.md)) for full setup examples, modes, endpoints and tuning options.

## Configuration

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `AIRDCPP_URL` | yes | `http://localhost:5600` | AirDC++ Web API base URL |
| `AIRDCPP_USER`, `AIRDCPP_PASS` | yes | empty | AirDC++ credentials |
| `BRIDGE_API_KEY` | yes | empty | Torznab and result-link API key |
| `BRIDGE_USERNAME`, `BRIDGE_PASSWORD` | yes | empty | qBittorrent-compatible login |
| `TMDB_API_KEY` | no | empty | Movie/series title enrichment |
| `SAVE_PATH` | no | `/downloads` | Path reported to Arr |
| `DOWNLOAD_CATEGORIES` | no | `radarr,sonarr,radarr4k,sonarr4k` | Accepted qBittorrent categories |
| `PUBLIC_URL` | conditional | request URL | Bridge URL used for download links |
| `AIRDCPP_WEB_URL` | no | empty | Enables links to AirDC++ folders |
| `COMPLETED_RATIO` | no | `1.5` | Virtual ratio reported after completion |
| `COMPLETED_SEEDING` | no | `false` | `false`: completed downloads are reported as `pausedUP` with their ratio limit reached, so Arr can **move** the files and remove the download. `true`: legacy `uploading` state, so Arr copies or hardlinks and leaves the download in AirDC++ (keeps it shared) |
| `ALLOW_FILE_DELETE` | no | `false` | Allows removal requests to delete downloaded data |
| `AIRDCPP_MAX_ACTIVE_SEARCHES` | no | `1` | Maximum simultaneous hub searches |
| `SEARCH_TIMEOUT` | no | `10` | Maximum seconds per search variant |
| `DOWNLOAD_SEARCH_TIMEOUT` | no | `30` | Maximum seconds to locate a source or prepare a folder when starting a download |
| `SEARCH_CACHE_TTL` | no | `300` | Positive result cache lifetime |
| `SEARCH_NEGATIVE_CACHE_TTL` | no | `30` | Empty result cache lifetime |
| `SEARCH_CACHE_SIZE` | no | `256` | Maximum cached searches |
| `SEARCH_MIN_ACCEPTED_RESULTS` | no | `5` | Result count before stopping variant expansion |
| `SEARCH_MAX_VARIANTS` | no | `4` | Maximum title variants per request |
| `SEARCH_MAX_RESULTS` | no | `1000` | Maximum AirDC++ results read |
| `SEASON_INSPECT_MAX` | no | `10` | Ambiguous folders inspected per season search (0–200) |
| `SEASON_INSPECT_TIMEOUT` | no | `5` | File-list inspection timeout in seconds (1–120) |
| `SEASON_INSPECT_CONCURRENCY` | no | `3` | Concurrent file-list inspections per season search (1–16) |
| `MUSIC_ENABLED` | no | `false` | Enables Lidarr album/artist searches (`t=music`, Audio categories) |
| `MUSIC_INSPECT_MAX` | no | `5` | Album folders whose file list is inspected to detect the codec (0–50) |
| `RSS_ENABLED` | no | `false` | Enables Virtual Torznab RSS background worker and RSS feed serving |
| `RSS_ARR_INSTANCES` | no | empty | Comma-separated `type\|url\|apikey` (or JSON) list of Radarr/Sonarr/Lidarr instances; empty = passive Zero-Config mode |
| `RSS_SEARCH_INTERVAL` | no | `600` | Base seconds between background RSS checks (60–86400, with jitter) |
| `RSS_MAX_SEARCHES_PER_HOUR`, `RSS_MAX_SEARCHES_PER_DAY` | no | `6`, `60` | Persistent hourly/daily search budget for Virtual RSS |
| `RSS_MAX_VARIANTS`, `RSS_SEASON_INSPECT_MAX` | no | `2`, `3` | Variant limit and max partial file-list opens per background check |
| `RSS_MIN_MISSING_AGE_HOURS` | no | `12.0` | Grace hours after release/air date before RSS searches AirDC++ |
| `RSS_RETENTION_DAYS`, `RSS_WATCHLIST_TTL_DAYS` | no | `14`, `30` | Feed retention days and passive watchlist TTL days |
| `RSS_SYNC_INTERVAL`, `RSS_INCLUDE_CUTOFF` | no | `1800`, `false` | `*arr` Wanted sync interval (s) and optional cutoff-unmet monitoring |
| `LOG_LEVEL` | no | `INFO` | Python logging level |
| `ALLOW_INSECURE` | no | `false` | Disables bridge authentication; isolated test networks only |

## Upgrade, troubleshooting and safety

- Existing v1 users must follow **[UPGRADING.md](UPGRADING.md)**. Do not point v2 at the old data directory without taking a backup first.
- `GET /health/live` checks the bridge process; `GET /health/ready` also checks AirDC++ connectivity; `GET /health/rss` reports Virtual RSS status and budget counters (without exposing URLs or keys).
- An Arr indexer test with no real query returns a clearly labelled validation item. It is never downloadable content.
- A search can take several seconds on first use. Repeated requests are normally served from cache.
- The bridge never deletes downloaded files unless `ALLOW_FILE_DELETE=true` and Arr explicitly requests deletion.

See [SECURITY.md](SECURITY.md) before exposing the service beyond a private LAN.

To update to a newer release:

```bash
docker compose pull
docker compose up -d
curl http://localhost:8001/health/ready
```

Back up the data volume before upgrading. Use a numbered `BRIDGE_IMAGE_TAG` when automatic updates are not desired.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/pyright
.venv/bin/pytest --cov=app
docker build -t airdcpp-torznab-bridge:local .
```

Licensed under [GPL-3.0](LICENSE).
