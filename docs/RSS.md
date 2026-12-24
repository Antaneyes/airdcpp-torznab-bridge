# Virtual RSS (Torznab RSS over AirDC++)

> **100% opt-in (`RSS_ENABLED=false` by default).** When disabled, the bridge works identically to standard on-demand search mode.

## Why Virtual RSS exists

Radarr, Sonarr and Lidarr automate new grabs by polling each indexer's RSS feed (**RSS Sync**, every ~15–60 minutes) rather than running active searches for every missing item.

Direct Connect / AirDC++ hubs **do not expose a global "latest uploads" feed** (generic wildcard searches are capped per peer or frowned upon by private hub operators).

**Virtual RSS** bridges this gap safely for private hubs:

1. Maintains a **wanted watchlist** synced from your `*arr` instances (or learned passively from your searches).
2. Runs a slow background worker that checks **one target at a time**, enforcing strict **hourly and daily budgets**, random jitter, exponential backoff, and always yielding to interactive searches.
3. Publishes newly discovered releases into SQLite with their discovery timestamp as `<pubDate>` and serves them on the standard Torznab RSS endpoints (`/torznab?t=movie`, `t=tvsearch`, `t=music`, and multi-category `t=search`).
4. On the next native **RSS Sync**, Radarr/Sonarr/Lidarr evaluates quality profiles, languages, Custom Formats and blocklists as usual and triggers the AirDC++ download automatically.

---

## Operating modes

### 1. `*arr`-Synced Mode (recommended)

Configure `RSS_ARR_INSTANCES` with your Radarr, Sonarr and/or Lidarr instances. The bridge periodically reads their *Wanted / Missing* lists:

- **Cross-instance deduplication**: if the same movie is missing in both `radarr` (1080p) and `radarr4k` (4K), it is searched **once** on the hub.
- **Automatic cleanup**: as soon as a title is downloaded and imported from **any** indexer (Prowlarr, manual grab, or AirDC++), it is removed from the watchlist on the next sync. Titles actively downloading in `*arr`'s queue (without warnings/errors) are also skipped.
- **Partial outage protection**: if you have multiple instances of the same media type (e.g. `radarr` + `radarr4k`) and one is temporarily unreachable/restarting, the bridge does **not** purge targets from the unreachable instance until all instances of that type respond cleanly.
- **Unreleased & `inCinemas` movies**:
  - `announced` / `tba` or unavailable movies are skipped.
  - `inCinemas` movies with a known future digital/physical release date wait until that release date.
  - `inCinemas` movies with no known digital date are deprioritized to a slow 4–7 day cadence and automatically wake up at high priority as soon as `*arr` reports a digital release.
- **Smart TV season grouping**:
  - Finished seasons with ≥ 3 missing episodes are grouped into **1 season-pack search** instead of searching episode by episode.
  - Ongoing seasons (fewer than 8 missing episodes, or with `nextAiring` / last episode aired < 14 days ago on a `continuing` series) are checked as individual aired episodes so new releases are caught promptly.
  - Specials (`S00`) are never grouped as season packs.

### 2. Passive Mode (*Zero-Config*)

Set `RSS_ENABLED=true` and leave `RSS_ARR_INSTANCES` empty (or omit one media type, e.g. sync Radarr via API and leave Sonarr passive):

- For media types without a configured `*arr` instance, the bridge automatically remembers searches performed by `*arr` and retries them in the background after at least 1 hour.
- Skips duplicate entries when `*arr` fires an ID search immediately followed by a text fallback.
- Removes the passive entry as soon as `*arr` starts a download (whether grabbed from RSS or from an interactive search).
- Passive entries expire after `RSS_WATCHLIST_TTL_DAYS` (default 30 days) and are soft-capped at 500 entries (oldest `last_seen_at` evicted first).

---

## Private-hub safety guardrails

| Safeguard | Behavior |
| --- | --- |
| **Persistent budget** | Caps searches per hour (`RSS_MAX_SEARCHES_PER_HOUR`, default `6`) and per day (`RSS_MAX_SEARCHES_PER_DAY`, default `60`). Stored in SQLite so restarts never reset the budget. |
| **Interactive priority** | Yields for 45 seconds after any interactive `*arr` search and shares the global `AIRDCPP_MAX_ACTIVE_SEARCHES` semaphore. |
| **Connected hub check** | Never runs or consumes budget if AirDC++ has no connected hub. |
| **Random jitter** | Applies random jitter to both worker intervals (`0.85x–1.25x`) and backoff delays (`0.85x–1.15x`). |
| **Exponential backoff** | Fresh releases (< 7 days, ≤ 4 checks): **4 h** → first month (< 30 days, ≤ 8 checks): **18 h** → older (≤ 14 checks): **4 days** → long backlog: **7 days**. After a new hit: **24 h** pause so `*arr` can grab and import it. |
| **Anti-starvation scheduler** | Never-checked targets run first (newest release first); re-checks run in fair overdue order (`next_check_at ASC`), letting backoff give recent releases higher frequency without ever starving older backlog items. |
| **Grace period for primary indexers** | `RSS_MIN_MISSING_AGE_HOURS` (default `12 h`) waits after digital/air release before searching AirDC++, giving Prowlarr/primary indexers first dibs. |
| **Persistent folder inspection cache** | Caches `(size, files, dirs)` of inspected TV series folders in SQLite so unchanged peer folders are **not reopened** on subsequent checks (30-day TTL; 24-hour TTL for 0-byte folders). Limits background inspection to `RSS_SEASON_INSPECT_MAX` (default `3`). |
| **Feed curation & live-peer refresh** | Caps published items at **8 per target**, balanced across resolutions (`2160p`, `1080p`, other), source tiers (`Remux`, `BluRay`, `WEB-DL`, `compact/mHD`) and languages (round-robin), deduplicating identical peer copies. If an original folder peer goes offline and another peer shares the same folder, the source pointer refreshes silently without emitting a duplicate RSS item. |
| **Zero-cost variant rotation** | Alternates between primary and secondary search variants on even/odd checks (e.g. `S07E05` on check 0 and `7x05` on check 1) without increasing queries per check. |

---

## Step-by-step setup

### Step 1. Configure `.env`

#### Example 1: Recommended (`*arr`-synced)

```env
RSS_ENABLED=true
RSS_ARR_INSTANCES=radarr|http://192.168.1.10:7878|RADARR_API_KEY,sonarr|http://192.168.1.10:8989|SONARR_API_KEY

# Safe defaults (can be omitted)
RSS_SEARCH_INTERVAL=600
RSS_MAX_SEARCHES_PER_HOUR=6
RSS_MAX_SEARCHES_PER_DAY=60
RSS_MAX_VARIANTS=2
RSS_SEASON_INSPECT_MAX=3
RSS_MIN_MISSING_AGE_HOURS=12
RSS_RETENTION_DAYS=14
RSS_SYNC_INTERVAL=1800
RSS_INCLUDE_CUTOFF=false
```

#### Example 2: Multi-instance (1080p + 4K + Lidarr)

```env
MUSIC_ENABLED=true
DOWNLOAD_CATEGORIES=radarr,radarr4k,sonarr,sonarr4k,lidarr

RSS_ENABLED=true
RSS_ARR_INSTANCES=radarr|http://192.168.1.10:7878|KEY1,radarr4k|http://192.168.1.10:7879|KEY2,sonarr|http://192.168.1.10:8989|KEY3,sonarr4k|http://192.168.1.10:8990|KEY4,lidarr|http://192.168.1.10:8686|KEY5
```

> JSON format is also supported:
> ```env
> RSS_ARR_INSTANCES=[{"name":"radarr","url":"http://192.168.1.10:7878","api_key":"KEY1"}]
> ```
> App type is inferred from the name prefix: `radarr*`, `sonarr*`, or `lidarr*`.

#### Example 3: Passive Mode (*Zero-Config*)

```env
RSS_ENABLED=true
RSS_ARR_INSTANCES=
RSS_WATCHLIST_TTL_DAYS=30
```

> **Note on `<AllowedHosts>`:** if your `*arr` instances restrict `<AllowedHosts>` in `config.xml`, `host.docker.internal` may return HTTP 400. Use your host LAN IP (e.g. `192.168.1.10`), Docker bridge IP (`172.17.0.1`), or container name on a shared Docker network.

### Step 2. Enable RSS in Radarr, Sonarr and Lidarr

In each app (`Settings → Indexers → AirDC++ Bridge`):

1. Enable **RSS**.
2. Verify categories:
   - **Radarr**: `2000` (optionally `2040` HD / `2045` UHD).
   - **Sonarr**: `5000` (optionally `5040` HD / `5045` UHD).
   - **Lidarr**: `3000`, `3010` (MP3), `3040` (Lossless) *(requires `MUSIC_ENABLED=true`)*.
3. Click **Test** and **Save**.

---

## Configuration reference

| Variable | Default | Valid range | Purpose |
| --- | --- | --- | --- |
| `RSS_ENABLED` | `false` | `true` / `false` | Enables the Virtual RSS background worker and RSS feed serving. |
| `RSS_ARR_INSTANCES` | *(empty)* | `type\|url\|apikey` list or JSON | `*arr` instances to sync Wanted/Missing lists from; empty enables passive Zero-Config mode. |
| `RSS_SEARCH_INTERVAL` | `600` | `60` – `86400` s | Base delay between background checks (`0.85x–1.25x` jitter applied). |
| `RSS_MAX_SEARCHES_PER_HOUR` | `6` | `1` – `60` | Maximum targets searched in the last hour (persisted in SQLite). |
| `RSS_MAX_SEARCHES_PER_DAY` | `60` | `1` – `500` | Maximum targets searched in the last 24 hours (persisted in SQLite). |
| `RSS_MAX_VARIANTS` | `2` | `1` – `4` | Maximum title variants per background check. |
| `RSS_SEASON_INSPECT_MAX` | `3` | `0` – `20` | Maximum ambiguous series folders inspected per background season search (`0` disables partial filelist opens in RSS). |
| `RSS_MIN_MISSING_AGE_HOURS` | `12.0` | `0.0` – `720.0` h | Grace period after release/air date before first RSS search (`0` disables delay). |
| `RSS_RETENTION_DAYS` | `14` | `1` – `90` days | Days discovered items remain in the RSS feed after `last_seen_at`. |
| `RSS_WATCHLIST_TTL_DAYS` | `30` | `1` – `180` days | Expiration TTL for passive Zero-Config entries (not used for `*arr`-synced targets). |
| `RSS_SYNC_INTERVAL` | `1800` | `120` – `86400` s | Interval between `*arr` Wanted/Missing syncs (default 30 min). |
| `RSS_INCLUDE_CUTOFF` | `false` | `true` / `false` | Also include *Cutoff Unmet* upgrade targets from Radarr, Sonarr and Lidarr at lower priority than true missing items. |

---

## Status & control endpoints

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `GET /health/rss` | None *(no URLs or secrets exposed)* | Live status: configured instance names/types, watchlist size, RSS feed items, folder cache entries, and hourly/daily budget counters. |
| `POST /rss/sync` | `?apikey=...` | Trigger an immediate `*arr` Wanted/Missing sync. |
| `POST /rss/check` | `?apikey=...` | Run 1 controlled background check for the next due target (or pass `&target_key=...`). Still enforces budget, cooldown and hub connectivity. |

```bash
curl http://localhost:8001/health/rss
curl -X POST "http://localhost:8001/rss/sync?apikey=YOUR_BRIDGE_API_KEY"
curl -X POST "http://localhost:8001/rss/check?apikey=YOUR_BRIDGE_API_KEY"
```
