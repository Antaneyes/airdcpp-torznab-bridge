# Changelog

All notable changes are documented here. This project follows semantic versioning.

## [Unreleased]

### Fixed

- Searches by ID (`tvdbid`, `imdbid`, `tmdbid`) no longer return results that declare a different ID of the same kind in their name (`{tvdb-393542}`, `{Tvdb=408436}`, `[tmdbid-…]`, `{imdb-tt…}`). The feed stamps the requested ID on every result, so Sonarr grabbed a homonymous series (e.g. *Genesis* 2021 instead of *Genesis* 2026).
- TV searches by ID also drop results whose first year (before the season marker) is more than one year away from the series' premiere year (homonyms without an ID tag).
- TV searches by ID now publish a title Sonarr recognises: the series title as Sonarr knows it (Sonarr's public metadata service, SkyHook, by TVDB ID; then the TMDB `en-US` title and the TVMaze name as fallbacks) with its premiere year, without ID tags, keeping season/episode, quality and language (`Mono Malo (2024) {Tvdb=408436} S01 …` → `Bad Monkey (2024) S01 …`). Before, Sonarr matched those releases only by ID and blocked automatic import (*importBlocked*). The real shared name is still used to find the source; the clean title is stored as the release name, so it is also the download name Arr sees in the client.
- Movie searches by ID drop results whose year right after the title is more than one year away from the movie's release year (`A Complete Unknown (2024)` when *Complete Unknown* (2016) was requested). Results without a year are kept.
- Movie searches by ID no longer accept a result that only matches the root of the title (`Océanos con David Attenborough (2025)` when *David Attenborough: A Life on Our Planet* (2020) was requested): it must start with that root and carry the movie's year, or declare the requested ID. Those discarded results no longer stop the search before the full title is tried.
- A year that belongs to the movie title (`Blade Runner 2049 (2017)`) is no longer taken for its release year.
- A movie whose title ends in a year-like number (`Blade Runner 2049`) no longer accepts results with neither that number, nor the release year, nor the requested ID (`Blade Runner [1080p]`).
- Movies and series titled with just a year (`1917`, `2012`, `1923`) are now found; before, every result was discarded. Movies must start with the title and also carry the release year or the requested ID.
- TV searches by ID for a series that shares its title with another one (TVDB adds the year: *Scrubs (2026)*) drop results without a year that were shared before the requested season or episode aired, or whose date is unknown (season 2 of the original *Scrubs*).
- In those titles, Spanish season markers (`T2`, `Temporada 2`) of the requested season are written as `S02`, which Sonarr parses.

### Added

- Every result dropped because it is not the requested movie or series is logged with its name, reason (`id`, `year`, `title`, `date`) and share date. The relevance filter also logs a sample of up to 10 names per reason.

## [2.1.0] - 2026-12-20

### Added

- Optional music support for Lidarr (`MUSIC_ENABLED=false` by default): `t=music` / `t=audio` with `artist`, `album` and `q`, `music-search` in caps and Audio categories `3000`/`3010`/`3040`. Album folders are matched by album name (whole words, artist prefix and self-titled albums handled) and artist (folder name or parent folders), inspected through partial file lists to detect the codec (`MUSIC_INSPECT_MAX`, default `5`), renamed as `Artist - Album (Year) [Codec]` and downloaded as the exact source folder (#16).
- New `COMPLETED_SEEDING` setting (default `false`) to choose between reporting finished downloads as `pausedUP` (Arr moves files and removes downloads) or legacy `uploading` (`true`, Arr copies/hardlinks and keeps them in AirDC++) (#15).

### Changed

- **Default behaviour for completed downloads:** completed downloads are now reported as `pausedUP` with the virtual ratio/seed limit reached (`COMPLETED_SEEDING=false`), allowing Radarr/Sonarr/Lidarr with *Remove Completed* enabled to move files instead of copying and clean up finished downloads from the queue. Set `COMPLETED_SEEDING=true` to preserve the previous `uploading` behaviour (#15).

### Fixed

- A download is now complete only when AirDC++ reports the bundle as `completed` (files in place and validated), capping progress below `1.0` while validating and handling `COMPLETED_RATIO=0` cleanly. Previously 99.9 % progress was enough, which could mark a large bundle as finished with tens of MB still pending (#15).
- The Torznab `category` attribute now follows the requested category family (`2000`, `5000` or `3000`) instead of always reporting `2000` for non-TV requests. With music disabled, Audio category searches no longer return video results labelled as movies (#16).

## [2.0.1] - 2026-12-19

### Added

- `DOWNLOAD_SEARCH_TIMEOUT` setting (default `30` s, `2..120`) to separate download source lookup / directory preparation timeouts from Torznab `SEARCH_TIMEOUT` (#14).
- `SEASON_INSPECT_CONCURRENCY` setting (default `3`, `1..16`) and higher upper bounds for `SEASON_INSPECT_MAX` (up to `200`) and `SEASON_INSPECT_TIMEOUT` (up to `120` s) (#13).

### Fixed

- Single-file TTH downloads now send `file_type: "tth"` in AirDC++ hub searches and log missing release IDs in `/api/v2/torrents/add` (#9).
- Single-file downloads now respect `SAVE_PATH` by sending `target_directory` to AirDC++ (#10).
- Season folder validation now ignores episode `0` specials (`2x00` / `S02E00`) when checking sequential episodes `1..N` (#11).
- Extended common technical suffix source detection with `BDRip`, `BRRip`, `Remux`, and `DVDRip` (#12).

## [2.0.0] - 2026-12-01

### Changed

- Promoted v2 to stable release after the `2.0.0-beta.*` cycle.
- Default Docker Compose and `.env.example` image tag updated from `beta` to `latest`.

### Security

- Applied Alpine OS security updates (`apk upgrade --no-cache`) in the runtime image to resolve `CVE-2026-124709` (`libcrypto3` / `libssl3`).

## [2.0.0-beta.5] - 2026-12-01

### Added

- Torznab `limit` and `offset` pagination, UHD subcategories (`2045`, `5045`), and `1x01` fallback queries for single-episode searches.
- Support for `hashes` filtering in `/api/v2/torrents/info` and Spanish ordinal season folder names (`1ª Temporada`, `2a Temp`).
- Automatic periodic pruning of unreferenced old `releases` rows and batch SQLite upserts.

### Changed

- Replaced deterministic qBittorrent `SID` cookies with revocable server-side session tokens and constant-time API key checks across all endpoints.
- Bounded metadata cache with TTL and parallel TMDB/TVMaze lookups.
- Precompiled regexes, single-pass relevance scoring, faster file/directory deduplication, cached AirDC++ auth headers, and skipped redundant fallback hub searches and unchanged SQLite writes.
- Reduced Docker build context by excluding `.venv`, caches, tests, and docs in `.dockerignore`.

### Fixed

- Tightened title boundary matching to reject unrelated longer titles while still allowing bracketed tags, editions, and localized movie subtitles.
- Deduplicated identical `(source_cid, source_path)` season results and enriched season suffixes with `1080i`, `4K` (`2160p`), and subfolder tags.
- Normalized IMDb IDs without `tt` prefix, uppercase infohashes, `t=tvsearch` default category, empty numeric Torznab params, and `target_name` filesystem characters.
- Added TTH fallback across users when the original source disconnects, fail-fast on failed filelists, `AirDCError` wrapping on `remove_bundle`, safe `bundle_id` reassignment, and accurate `completed` byte count in `/api/v2/torrents/info`.
- Inferred `Spanish` language for original Spanish titles (`original_language == "es"`) when no other language is declared.

## [2.0.0-beta.4] - 2026-08-15

### Fixed

- Season downloads now use Sonarr-compatible bundle names and stay inside the configured AirDC++ download directory.
- Season inspection now works when the same user's file list is already open in another directory.
- Concurrent searches and result links coordinate file-list navigation per user and restore the previous directory after inspection.
- The runtime image no longer includes `pip` or its unused vendored build dependencies.

## [2.0.0-beta.3] - 2026-08-05

### Added

- Searches retry title variants without diacritics for hubs that distinguish accented text.
- Season searches prioritize directory results before falling back to mixed result types.
- A documented design for optional synthetic RSS support is preserved for future work.

### Fixed

- Valid season folders are less likely to be hidden by a hub's per-user limit on individual file results.

## [2.0.0-beta.2] - 2026-08-05

### Added

- Season and episode search support for nested and mixed-season folders.
- Selective AirDC++ bundles that download only the requested season.
- Clickable links from Arr results to the source folder in AirDC++.
- Automatic, idempotent import of v1 `bridge_hashes.json` state.
- Configurable public URLs, download categories, save paths and virtual ratio.
- Bilingual install and upgrade documentation.

### Changed

- Rewritten as a modular asynchronous FastAPI application with SQLite persistence.
- Stricter title/year relevance, language hints and real AirDC++ publication dates.
- Authentication is required by default for Torznab and qBittorrent-compatible APIs.
- Docker container runs read-only as an unprivileged user with all capabilities dropped.

### Fixed

- Arr indexer validation no longer masquerades as a real movie result.
- Short titles, translated titles and folders containing multiple seasons are handled safely.
- An already-open AirDC++ file list is reused safely when it is already at the required folder.
- Completed downloads report compatible queue state, content paths and ratio.

### Known limitations

- Language detection depends on explicit release-name hints or reliable title metadata.
- The AirDC++ date is the best date exposed by the hub and may be much older than the upload date.
- Folder inspection can fail when a remote user's file list is unavailable or already open in another session.
- v2 remains a beta until selective season downloads have received broader real-world testing.
