# Changelog

All notable changes are documented here. This project follows semantic versioning.

## [2.2.4] - 2026-12-24

### Added

- **Diacritic-agnostic ADC substring search (`diacritic_agnostic_pattern`):** Because ADC peers match search tokens as literal case-insensitive substrings without accent folding, `search_variants()` now splits accented words (preserving `ñ`/`Ñ`) into their longest unaccented fragment when safe (`>= 4` chars per fragment, `>= 5` chars when it is the sole meaningful word, and never dropping words down to a single yearless word). A single hub query (e.g. `Tibur 1975`, `Misi imposible 2023`, `Entrega al mite 2026`) now returns **both** accented and unaccented releases simultaneously—cutting hub search time in half and allowing `max_variants=2` (e.g. RSS) to cover Spanish accented + Spanish unaccented + English in 2 searches—while keeping the exact accented title behind as a safety fallback and automatically falling back to accented + unaccented pairs for short titles (`Amélie`, `Río`, `La misión`).

## [2.2.3] - 2026-12-24

### Fixed

- **Movie year placement before technical tags (`_insert_movie_year`):** when a movie release lacks a year in its raw hub name (e.g. `Primetime [WEB-DL 1080p ...].mkv`, `El.Padrino.1080p.BluRay.x264.mkv`), `(YYYY)` is now inserted right after the movie title and before `[...]` / technical tags instead of at the end. Prevents Radarr from parsing technical tags into the movie title and blocking automatic import (`importBlocked`).
- **Episode `SxEE` interleaving:** single-episode searches now interleave `SxxExx` and `SxEE` for the top 2 titles (`[v0 SxxExx, v1 SxxExx, v0 SxEE, v1 SxEE, ...]`) before secondary aliases, preventing Spanish `7x02`-style episodes from being pushed past `SEARCH_MAX_VARIANTS` (e.g. *Bright Minds 7x02*).
- **Smarter diacritic variant ordering and `ñ` preservation:** `search_variants()` now emits primary semantic titles (e.g. Spanish + English) before their unaccented counterparts in blocks—so accented Spanish titles no longer push the original English title out of top slots while still covering unaccented hub releases—and preserves `ñ`/`Ñ` when stripping accents so searches do not waste hub anti-flood cycles on zero-result `ñ → n` queries (e.g. `El senor de los anillos`).
- **Non-Latin titles containing digits:** `has_latin_script()` now rejects non-Latin titles that only passed because of digits (e.g. `ゴジラ-0.0`), while preserving numeric titles (`1917`, `300`, `9-1-1`), saving ~30–40 s of wasted hub searches.
- **Torznab subcategories in XML:** `feed_xml()` now emits matching subcategories alongside base categories (`2040`/`2045` for Movies HD/UHD, `5040`/`5045` for TV HD/UHD, and `3010`/`3040` for Audio MP3/Lossless), matching `caps_xml()` for Radarr/Sonarr/Lidarr category filters.
- **Clean shutdown of in-flight searches:** `AsyncTTLCache.close()` cancels and awaits active shielded search tasks before closing `httpx.AsyncClient`, and cleanup `DELETE` calls guard `not self.http.is_closed` to prevent `RuntimeError` during container restarts.

## [2.2.2] - 2026-12-23

### Changed

- Overhauled Docker/application logging for clarity and signal-to-noise ratio:
  - Unified compact format (`YYYY-MM-DD HH:MM:SS INFO  [component] message`) across app and `uvicorn.error`, silencing noisy `httpx`, `httpcore`, `uvicorn.access`, `aiosqlite` and `asyncio` loggers.
  - Startup log now reports the exact bridge version (`v2.2.2`) and active runtime settings without exposing credentials.
  - Moved routine HTTP polling (`/api/v2/torrents/info`, `/api/v2/app/*`, `/health/*`, expected `403` session probes) and internal search pipeline chatter (per-variant traces, relevance filter counters, hub anti-flood waits, partial filelist inspections) to `DEBUG`.
  - Added concise `INFO` logs for meaningful events: 1-line search summaries (type, title, season/episode, IDs, result count, variants or cache hit, duration) and download lifecycle transitions (`Descarga iniciada`, `Descarga completada`, `Descarga fallida o ausente en AirDC++`, `Descarga eliminada`) with human-readable sizes.
  - Added detailed `DEBUG` rejection breakdown for season deep inspection (`dirs_raw`, `candidatos`, `verificados`, `suprimidos`, `descartados` and observed subfolder names when a candidate fails validation).

### Fixed

- Fixed TV season deep inspection dropping valid parent series folders from DC++/NMDC peers that report `size = 0` and/or `files = 0` when episodes live exclusively in season subfolders (e.g. `Series {tvdb-295837}` showing `0 B` with 3 season subdirectories) (#19). Known small folders (`0 < size < 100 MiB`) and single-file non-nested folders are still rejected, and folders with confirmed `size > 0` retain inspection priority over `size = 0` candidates.
- Explicit season folders reported with `size = 0` are now inspected via partial filelist so their real video size is computed instead of being discarded.
- Aligned `_season_folder_filter` with `_filter_and_score` so folders whose `{tvdb/tmdb/imdb}` tag matches the requested series ID are accepted even when followed by a subtitle or alternate title separator (#19).

## [2.2.1] - 2026-12-23

### Fixed

- Single-file and direct search downloads (`_search_and_download`) now send the normalised `target_name` (preserving the file extension) to AirDC++, matching `_download_filelist_directory` and `_download_selected_files`. This ensures Radarr and Sonarr can automatically import downloaded files whose raw hub filename lacked a release year or used a non-canonical localised title (e.g. `Primetime [WEB-DL ...].mkv` → `Primetime [WEB-DL ...] (2026) SPANISH.mkv`).
- Bare numeric resolutions (`2160`, `1080`, `720`) appearing without a `p` suffix after a year or season/episode marker (e.g. `Bright.Minds.7x02.1080.mkv`) are now normalised to `2160p`/`1080p`/`720p` so Sonarr/Radarr do not misclassify them as `720p`.

## [2.2.0] - 2026-12-23

### Added

- Automatic hub anti-flood handling: honours `queue_time` returned by AirDC++ `hub_search` (for both searches and download source lookups) instead of wasting `SEARCH_TIMEOUT` while a search is still queued.
- Torznab `tv-search` capabilities now advertise `tmdbid` (`q,season,ep,imdbid,tvdbid,tmdbid`).
- Sonarr SkyHook metadata lookup (`skyhook.sonarr.tv/v1/tvdb/shows/en/{tvdb_id}`, executed in parallel with TMDB/TVMaze) to obtain the canonical Sonarr series title, premiere year and episode air dates, avoiding `importBlocked` on automatic grabs of localised Spanish/Catalan series names (inspired by #17).
- Arr-friendly Torznab title normalisation (preserving `source_name` intact for AirDC++ downloads): strips collection/group prefixes (`[Ciclo ...] - `, `[MEGAPACK]`, leading saga numbers) and TV `{tmdb/tvdb}` tags, converts Spanish season markers (`T1`, `Temporada 1`, `6ª Temporada`) to `S01`–`S99`, normalises Spanish quality shorthands (`BR1080`, `BRM1080`, `BDrip1080p`, `WEBDL1080`, `m1080p`/`m2160p`, `BDRemux`/`UHDRemux` without resolution, `[4KHDR]`/`[1080]`) and appends `SPANISH` when Spanish is confirmed so Radarr/Sonarr language parsers and custom formats recognise it reliably.
- Deep validation and sanitisation of messy DC++ TV season folders: detects multi-season packs (`S01-S09`, `Temp. 1 a 3`, `Las 5 Temp.`, `Serie Completa`), verifies suspicious explicit-season folders (subdirectories, ≥25 files or ≥80 GiB) replacing mixed seasons with selective bundles (`selected_files`) and suppressing mislabelled folders, descends 1 extra level into quality subfolders (`Temporada 11/1080p/`), supports `.ts`/`.webm`, combined episodes (`10X17x18`, `S01E01-E02`, `S00EP01`), numbered-only files inside explicit season folders, and non-contiguous Season `0` (`Specials`/`Especiales`).

### Changed

- Non-season video searches send `file_type="video"` and `min_size=50 MiB` (fixing the ignored `size_min` field), avoiding wasting per-user ADC result limits on `.nfo`/`.jpg`/`.srt` files.
- Season folder inspection pre-filters wrong seasons, non-TV paths (`/Juegos/`, `/Comics/`, `/Musica/`, `/Peliculas/`, etc.), `Extras` and audio/OST folders before opening partial file lists, and uses canonical Sonarr technical tokens (`WEB-DL`, `H.264`, `H.265`, `DDP 5.1`, ≥80 % consensus, explicit resolution overriding `Master 4K`/`UHD`).
- TV searches isolate cache keys by premiere year (`tv_first_air_year`) to prevent collisions between homonymous series (e.g. `Shogun 1980` vs `2024`), and skip non-Latin title variants when Latin-script titles are available.

### Fixed

- Prevented overly generic search roots and false positives on Spanish/English titles (`Si la vida te da mandarinas` truncating to `Si` and matching `Si es martes, es asesinato` via bare `es` in `_TITLE_BOUNDARY_RE`; `Perdidos en el espacio` via `en`; Korean variants searched before Spanish) (#18).
- Rejected releases declaring conflicting `{tmdb/tvdb/imdb}` IDs, movie remakes/sequels on ID-only searches (resolving movie `year` automatically from TMDB), TV homonyms by premiere year (`One Piece 1999` vs `2023`, `Shogun 1980` vs `2024`) and yearless homonymous folders shared before the series/season air date (`air_dates` vs `published_at`) (#17, #18).
- Added TMDB `/3/find/{tvdb_id}` and TVMaze `thetvdb` fallback when `imdb` returns 404 (fixing anime/TV ID-only lookups such as `Dragon Ball Z`), and dropped TVMaze non-ES (`country=None`) non-Latin AKAs.
- Fixed availability counting (`users["count"]`), `_` tokenisation, numeric/apostrophe/acronym movie titles (`1917`, `300`, `Blade Runner 2049`, `Ocean's Eleven`, `E.T.`, `A.I.`, `La saga ...`, `Star Wars` Episodio IV), combined single-episode matching (`10X17x18`), and language inference not overwriting explicit English-only releases.
- Improved Lidarr music search: cleans `/` in search terms (`AC/DC`), handles scene underscore FLACs and `CD`/`LP` prefixes, protects self-titled albums (`Metallica / Metallica`) from discography/tribute/cover false positives, and cleans `display_name` formatting.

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
