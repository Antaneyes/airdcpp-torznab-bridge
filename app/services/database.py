import json
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from app.models import DownloadRecord, DownloadState, RssFeedItem, SearchResult, WatchlistItem

SCHEMA_VERSION = 8
DEFAULT_RELEASE_RETENTION_SECONDS = 7 * 86400
DEFAULT_FOLDER_CACHE_TTL_SECONDS = 7 * 86400
PRUNE_INTERVAL_SECONDS = 86400


class Repository:
    def __init__(self, path: Path):
        self.path = path
        self._last_prune = 0.0

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute("PRAGMA foreign_keys=ON")
            yield db

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            version_row = await (await db.execute("PRAGMA user_version")).fetchone()
            version = int(version_row[0]) if version_row else 0
            if self.path.stat().st_size > 0 and version < SCHEMA_VERSION:
                backup = self.path.with_suffix(f".db.v{version}.bak-{int(time.time())}")
                shutil.copy2(self.path, backup)
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS hashes (
                    tth TEXT PRIMARY KEY,
                    hex TEXT UNIQUE NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_hashes_hex ON hashes(hex);
                CREATE TABLE IF NOT EXISTS bundles (
                    bundle_id TEXT PRIMARY KEY,
                    tth TEXT NOT NULL,
                    category TEXT DEFAULT 'radarr'
                );
                CREATE TABLE IF NOT EXISTS finished (
                    tth TEXT PRIMARY KEY,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS releases (
                    release_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    tth TEXT,
                    item_type TEXT NOT NULL,
                    source_id TEXT,
                    query TEXT NOT NULL,
                    published_at INTEGER NOT NULL DEFAULT 0,
                    availability INTEGER NOT NULL DEFAULT 1,
                    languages TEXT NOT NULL DEFAULT '[]',
                    source_name TEXT,
                    source_path TEXT,
                    source_cid TEXT,
                    source_hub_url TEXT,
                    download_via_filelist INTEGER NOT NULL DEFAULT 0,
                    selected_files TEXT NOT NULL DEFAULT '[]',
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS downloads (
                    download_id TEXT PRIMARY KEY,
                    release_id TEXT NOT NULL,
                    bundle_id TEXT UNIQUE,
                    category TEXT NOT NULL,
                    name TEXT NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    downloaded INTEGER NOT NULL DEFAULT 0,
                    speed INTEGER NOT NULL DEFAULT 0,
                    eta INTEGER NOT NULL DEFAULT 8640000,
                    added_on INTEGER NOT NULL,
                    completed_on INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(release_id) REFERENCES releases(release_id)
                );
                CREATE INDEX IF NOT EXISTS idx_downloads_bundle ON downloads(bundle_id);
                CREATE INDEX IF NOT EXISTS idx_downloads_category ON downloads(category);
                CREATE TABLE IF NOT EXISTS rss_watchlist (
                    target_key TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    year TEXT,
                    imdb_id TEXT,
                    tmdb_id TEXT,
                    tvdb_id TEXT,
                    season INTEGER,
                    episode INTEGER,
                    artist TEXT,
                    album TEXT,
                    released_at INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    last_checked_at INTEGER NOT NULL DEFAULT 0,
                    next_check_at INTEGER NOT NULL DEFAULT 0,
                    check_count INTEGER NOT NULL DEFAULT 0,
                    last_found_count INTEGER NOT NULL DEFAULT 0,
                    last_hit_at INTEGER NOT NULL DEFAULT 0,
                    expires_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_rss_watchlist_next ON rss_watchlist(next_check_at);
                CREATE TABLE IF NOT EXISTS rss_items (
                    release_id TEXT PRIMARY KEY,
                    target_key TEXT NOT NULL,
                    category TEXT NOT NULL,
                    imdb_id TEXT,
                    tmdb_id TEXT,
                    tvdb_id TEXT,
                    season INTEGER,
                    episode INTEGER,
                    discovered_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    FOREIGN KEY(release_id) REFERENCES releases(release_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_rss_items_cat_disc ON rss_items(category, discovered_at DESC);
                CREATE TABLE IF NOT EXISTS inspected_folder_cache (
                    cache_key TEXT PRIMARY KEY,
                    folder_size INTEGER NOT NULL,
                    folder_files INTEGER NOT NULL,
                    folder_dirs INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rss_budget_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    searched_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rss_budget_time ON rss_budget_log(searched_at);
                """
            )
            columns = {row[1] for row in await (await db.execute("PRAGMA table_info(releases)")).fetchall()}
            if "published_at" not in columns:
                await db.execute("ALTER TABLE releases ADD COLUMN published_at INTEGER NOT NULL DEFAULT 0")
            if "availability" not in columns:
                await db.execute("ALTER TABLE releases ADD COLUMN availability INTEGER NOT NULL DEFAULT 1")
            if "languages" not in columns:
                await db.execute("ALTER TABLE releases ADD COLUMN languages TEXT NOT NULL DEFAULT '[]'")
            for column in ("source_name", "source_path", "source_cid", "source_hub_url"):
                if column not in columns:
                    await db.execute(f"ALTER TABLE releases ADD COLUMN {column} TEXT")
            if "download_via_filelist" not in columns:
                await db.execute("ALTER TABLE releases ADD COLUMN download_via_filelist INTEGER NOT NULL DEFAULT 0")
            if "selected_files" not in columns:
                await db.execute("ALTER TABLE releases ADD COLUMN selected_files TEXT NOT NULL DEFAULT '[]'")
            await self._import_v1_json(db)
            await self._migrate_legacy(db)
            await db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            await db.commit()
        await self.prune_old_releases()

    async def _import_v1_json(self, db: aiosqlite.Connection) -> None:
        """Importa de forma idempotente la persistencia JSON usada por v1."""
        legacy_path = self.path.parent / "bridge_hashes.json"
        if not legacy_path.is_file():
            return
        backup_path = self.path.parent / "bridge_hashes.json.v1.bak"
        if not backup_path.exists():
            shutil.copy2(legacy_path, backup_path)
        try:
            data = json.loads(legacy_path.read_text(encoding="utf-8") or "{}")
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(data, dict):
            return
        if "hashes" in data:
            hashes = data.get("hashes", {})
            bundles = data.get("bundles", {})
            categories = data.get("categories", {})
            finished = data.get("finished", {})
        else:
            hashes, bundles, categories, finished = data, {}, {}, {}
        if isinstance(hashes, dict):
            await db.executemany(
                "INSERT OR IGNORE INTO hashes(tth,hex) VALUES(?,?)",
                [(str(tth), str(hex_hash)) for tth, hex_hash in hashes.items() if tth and hex_hash],
            )
        if isinstance(bundles, dict):
            await db.executemany(
                "INSERT OR IGNORE INTO bundles(bundle_id,tth,category) VALUES(?,?,?)",
                [
                    (str(bundle_id), str(tth), str(categories.get(bundle_id, "radarr")))
                    for bundle_id, tth in bundles.items()
                    if bundle_id and tth
                ],
            )
        if isinstance(finished, dict):
            await db.executemany(
                "INSERT OR IGNORE INTO finished(tth,data) VALUES(?,?)",
                [(str(tth), json.dumps(value)) for tth, value in finished.items() if tth],
            )

    async def _migrate_legacy(self, db: aiosqlite.Connection) -> None:
        rows = await (await db.execute("SELECT bundle_id, tth, category FROM bundles")).fetchall()
        for bundle_id, tth, category in rows:
            hex_row = await (await db.execute("SELECT hex FROM hashes WHERE tth=?", (tth,))).fetchone()
            if not hex_row:
                continue
            release_id = hex_row[0]
            finished_row = await (await db.execute("SELECT data FROM finished WHERE tth=?", (tth,))).fetchone()
            data = json.loads(finished_row[0]) if finished_row else {}
            name = data.get("name", f"legacy-{bundle_id}")
            size = int(data.get("size", 0))
            await db.execute(
                """INSERT OR IGNORE INTO releases
                (release_id,name,size,tth,item_type,source_id,query,published_at,availability,languages,
                 source_name,source_path,source_cid,source_hub_url,download_via_filelist,selected_files,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (release_id, name, size, tth, "file", None, "legacy", 0, 1, "[]", None, None, None, None, 0, "[]",
                 int(time.time())),
            )
            state = DownloadState.COMPLETED if finished_row else DownloadState.QUEUED
            await db.execute(
                """INSERT OR IGNORE INTO downloads
                (download_id,release_id,bundle_id,category,name,size,state,progress,downloaded,speed,eta,added_on,completed_on)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    release_id,
                    release_id,
                    bundle_id,
                    category or "radarr",
                    name,
                    size,
                    state,
                    float(data.get("progress", 1 if finished_row else 0)),
                    int(data.get("downloaded", size if finished_row else 0)),
                    0,
                    0 if finished_row else 8640000,
                    int(data.get("added_on", time.time())),
                    int(data.get("completion_on", 0)),
                ),
            )

    @staticmethod
    def _release_row(result: SearchResult, now: int) -> tuple:
        return (
            result.release_id,
            result.name,
            result.size,
            result.tth,
            result.item_type,
            str(result.source_id) if result.source_id is not None else None,
            result.query,
            result.published_at,
            result.availability,
            json.dumps(result.languages),
            result.source_name,
            result.source_path,
            result.source_cid,
            result.source_hub_url,
            int(result.download_via_filelist),
            json.dumps(result.selected_files),
            now,
        )

    async def count_hashes(self) -> int:
        async with self._connect() as db:
            row = await (await db.execute("SELECT COUNT(*) FROM hashes")).fetchone()
            return int(row[0]) if row else 0

    async def save_hash(self, tth: str, hex_hash: str) -> None:
        async with self._connect() as db:
            await db.execute("INSERT OR IGNORE INTO hashes(tth,hex) VALUES(?,?)", (tth, hex_hash))
            await db.commit()

    async def tth_for_hash(self, hex_hash: str) -> str | None:
        async with self._connect() as db:
            row = await (await db.execute("SELECT tth FROM hashes WHERE hex=?", (hex_hash,))).fetchone()
            return row[0] if row else None

    async def save_release(self, result: SearchResult) -> None:
        await self.save_releases([result])

    async def save_releases(self, results: list[SearchResult]) -> None:
        if not results:
            return
        now = int(time.time())
        release_rows = [self._release_row(result, now) for result in results]
        hash_rows = [(result.tth, result.release_id) for result in results if result.tth]
        async with self._connect() as db:
            await db.executemany(
                """INSERT INTO releases
                (release_id,name,size,tth,item_type,source_id,query,published_at,availability,languages,
                 source_name,source_path,source_cid,source_hub_url,download_via_filelist,selected_files,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(release_id) DO UPDATE SET
                    name=excluded.name,
                    size=excluded.size,
                    tth=excluded.tth,
                    item_type=excluded.item_type,
                    source_id=excluded.source_id,
                    query=excluded.query,
                    published_at=excluded.published_at,
                    availability=excluded.availability,
                    languages=excluded.languages,
                    source_name=excluded.source_name,
                    source_path=excluded.source_path,
                    source_cid=excluded.source_cid,
                    source_hub_url=excluded.source_hub_url,
                    download_via_filelist=excluded.download_via_filelist,
                    selected_files=excluded.selected_files,
                    created_at=excluded.created_at""",
                release_rows,
            )
            if hash_rows:
                await db.executemany("INSERT OR IGNORE INTO hashes(tth,hex) VALUES(?,?)", hash_rows)
            await db.commit()
        if time.monotonic() - self._last_prune >= PRUNE_INTERVAL_SECONDS:
            await self.prune_old_releases()

    async def prune_old_releases(self, max_age_seconds: int = DEFAULT_RELEASE_RETENTION_SECONDS) -> int:
        cutoff = int(time.time()) - max_age_seconds
        async with self._connect() as db:
            cursor = await db.execute(
                """DELETE FROM releases
                WHERE created_at < ?
                  AND release_id NOT IN (SELECT release_id FROM downloads)
                  AND release_id NOT IN (SELECT release_id FROM rss_items)""",
                (cutoff,),
            )
            await db.commit()
            self._last_prune = time.monotonic()
            return cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0

    async def get_release(self, release_id: str) -> SearchResult | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("SELECT * FROM releases WHERE release_id=?", (release_id,))).fetchone()
            if not row:
                return None
            data = {
                k: row[k]
                for k in (
                    "release_id",
                    "name",
                    "size",
                    "tth",
                    "item_type",
                    "source_id",
                    "query",
                    "published_at",
                    "source_name",
                    "source_path",
                    "source_cid",
                    "source_hub_url",
                    "download_via_filelist",
                )
            }
            data["availability"] = row["availability"]
            data["languages"] = json.loads(row["languages"])
            data["selected_files"] = json.loads(row["selected_files"])
            return SearchResult(**data)

    async def save_download(self, record: DownloadRecord) -> None:
        await self.save_downloads([record])

    async def save_downloads(self, records: list[DownloadRecord]) -> None:
        if not records:
            return
        rows = [tuple(record.model_dump().values()) for record in records]
        bundle_reassignments = [
            (record.bundle_id, record.download_id) for record in records if record.bundle_id is not None
        ]
        async with self._connect() as db:
            if bundle_reassignments:
                await db.executemany(
                    "UPDATE downloads SET bundle_id=NULL WHERE bundle_id=? AND download_id!=?",
                    bundle_reassignments,
                )
            await db.executemany(
                """INSERT INTO downloads
                (download_id,release_id,bundle_id,category,name,size,state,progress,downloaded,speed,eta,added_on,completed_on)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(download_id) DO UPDATE SET
                    release_id=excluded.release_id,
                    bundle_id=excluded.bundle_id,
                    category=excluded.category,
                    name=excluded.name,
                    size=excluded.size,
                    state=excluded.state,
                    progress=excluded.progress,
                    downloaded=excluded.downloaded,
                    speed=excluded.speed,
                    eta=excluded.eta,
                    added_on=excluded.added_on,
                    completed_on=excluded.completed_on""",
                rows,
            )
            await db.commit()

    async def list_downloads(self, category: str | None = None) -> list[DownloadRecord]:
        query = "SELECT * FROM downloads WHERE state != 'removed'"
        params: tuple[str, ...] = ()
        if category:
            query += " AND lower(category)=lower(?)"
            params = (category,)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(query, params)).fetchall()
            return [DownloadRecord(**dict(row)) for row in rows]

    async def get_download(self, download_id: str) -> DownloadRecord | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("SELECT * FROM downloads WHERE download_id=?", (download_id,))).fetchone()
            return DownloadRecord(**dict(row)) if row else None

    async def mark_removed(self, download_id: str) -> None:
        async with self._connect() as db:
            await db.execute("UPDATE downloads SET state='removed' WHERE download_id=?", (download_id,))
            await db.commit()

    async def update_category(self, download_id: str, category: str) -> None:
        async with self._connect() as db:
            await db.execute("UPDATE downloads SET category=? WHERE download_id=?", (category, download_id))
            await db.commit()

    # --- Virtual RSS Watchlist & Feed ---

    async def sync_arr_watchlist(
        self, items: list[WatchlistItem], synced_media_types: set[str], now: int
    ) -> tuple[int, int]:
        """Sincroniza los objetivos de *arr: inserta/actualiza activos y retira los ya descargados."""
        active_keys = {item.target_key for item in items}
        added = 0
        removed = 0
        async with self._connect() as db:
            if synced_media_types:
                placeholders = ",".join("?" for _ in synced_media_types)
                existing_rows = await (
                    await db.execute(
                        f"SELECT target_key FROM rss_watchlist WHERE source='arr' AND media_type IN ({placeholders})",
                        tuple(synced_media_types),
                    )
                ).fetchall()
                existing_keys = {str(r[0]) for r in existing_rows}
                stale_keys = existing_keys - active_keys
                if stale_keys:
                    stale_placeholders = ",".join("?" for _ in stale_keys)
                    cur = await db.execute(
                        f"DELETE FROM rss_watchlist WHERE source='arr' AND target_key IN ({stale_placeholders})",
                        tuple(stale_keys),
                    )
                    removed = cur.rowcount or 0
                # Si tenemos sync real de *arr para este media_type, limpiar duplicados pasivos ya resueltos.
                if active_keys:
                    act_ph = ",".join("?" for _ in active_keys)
                    await db.execute(
                        f"DELETE FROM rss_watchlist WHERE source='passive' AND target_key IN ({act_ph})",
                        tuple(active_keys),
                    )
            for item in items:
                cur = await db.execute(
                    """INSERT INTO rss_watchlist
                    (target_key,source,media_type,category,title,year,imdb_id,tmdb_id,tvdb_id,
                     season,episode,artist,album,released_at,created_at,last_seen_at,
                     last_checked_at,next_check_at,check_count,last_found_count,last_hit_at,expires_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(target_key) DO UPDATE SET
                        source='arr',
                        title=excluded.title,
                        year=COALESCE(excluded.year, rss_watchlist.year),
                        imdb_id=COALESCE(excluded.imdb_id, rss_watchlist.imdb_id),
                        tmdb_id=COALESCE(excluded.tmdb_id, rss_watchlist.tmdb_id),
                        tvdb_id=COALESCE(excluded.tvdb_id, rss_watchlist.tvdb_id),
                        season=excluded.season,
                        episode=excluded.episode,
                        artist=excluded.artist,
                        album=excluded.album,
                        released_at=excluded.released_at,
                        check_count=CASE
                            WHEN rss_watchlist.released_at = 0 AND excluded.released_at > 0 THEN 0
                            ELSE rss_watchlist.check_count
                        END,
                        next_check_at=CASE
                            WHEN rss_watchlist.released_at = 0 AND excluded.released_at > 0
                                THEN excluded.next_check_at
                            WHEN rss_watchlist.check_count = 0
                                AND (excluded.released_at > 0 OR rss_watchlist.released_at != excluded.released_at)
                                THEN excluded.next_check_at
                            ELSE rss_watchlist.next_check_at
                        END,
                        last_seen_at=excluded.last_seen_at,
                        expires_at=0""",
                    (
                        item.target_key,
                        "arr",
                        item.media_type,
                        item.category,
                        item.title,
                        item.year,
                        item.imdb_id,
                        item.tmdb_id,
                        item.tvdb_id,
                        item.season,
                        item.episode,
                        item.artist,
                        item.album,
                        item.released_at,
                        item.created_at or now,
                        now,
                        item.last_checked_at,
                        item.next_check_at,
                        item.check_count,
                        item.last_found_count,
                        item.last_hit_at,
                        0,
                    ),
                )
                if cur.rowcount:
                    added += 1
            await db.commit()
        return added, removed

    async def upsert_passive_watchlist(self, item: WatchlistItem, now: int, max_passive: int = 500) -> None:
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO rss_watchlist
                (target_key,source,media_type,category,title,year,imdb_id,tmdb_id,tvdb_id,
                 season,episode,artist,album,released_at,created_at,last_seen_at,
                 last_checked_at,next_check_at,check_count,last_found_count,last_hit_at,expires_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(target_key) DO UPDATE SET
                    last_seen_at=excluded.last_seen_at,
                    expires_at=CASE
                        WHEN rss_watchlist.source='passive' THEN excluded.expires_at
                        ELSE rss_watchlist.expires_at
                    END""",
                (
                    item.target_key,
                    "passive",
                    item.media_type,
                    item.category,
                    item.title,
                    item.year,
                    item.imdb_id,
                    item.tmdb_id,
                    item.tvdb_id,
                    item.season,
                    item.episode,
                    item.artist,
                    item.album,
                    item.released_at,
                    item.created_at or now,
                    now,
                    item.last_checked_at,
                    item.next_check_at,
                    item.check_count,
                    item.last_found_count,
                    item.last_hit_at,
                    item.expires_at,
                ),
            )
            if max_passive > 0:
                await db.execute(
                    """DELETE FROM rss_watchlist
                    WHERE source='passive'
                      AND target_key NOT IN (
                          SELECT target_key FROM rss_watchlist
                          WHERE source='passive'
                          ORDER BY last_seen_at DESC, created_at DESC
                          LIMIT ?
                      )""",
                    (max_passive,),
                )
            await db.commit()

    async def remove_passive_target(self, target_key: str) -> None:
        """Elimina una entrada pasiva concreta de la watchlist por target_key."""
        async with self._connect() as db:
            await db.execute("DELETE FROM rss_watchlist WHERE target_key=? AND source='passive'", (target_key,))
            await db.commit()

    async def remove_passive_by_release(self, release_id: str) -> None:
        """Cuando *arr descarga un release, elimina su entrada pasiva de la watchlist."""
        async with self._connect() as db:
            row = await (
                await db.execute("SELECT target_key FROM rss_items WHERE release_id=?", (release_id,))
            ).fetchone()
            if row:
                await db.execute("DELETE FROM rss_watchlist WHERE target_key=? AND source='passive'", (row[0],))
                await db.commit()

    async def next_due_watchlist_item(self, now: int) -> WatchlistItem | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute(
                "DELETE FROM rss_watchlist WHERE source='passive' AND expires_at > 0 AND expires_at < ?",
                (now,),
            )
            await db.commit()
            row = await (
                await db.execute(
                    """SELECT * FROM rss_watchlist
                    WHERE next_check_at <= ?
                    ORDER BY
                        CASE WHEN check_count = 0 THEN 0 ELSE 1 END,
                        CASE WHEN check_count = 0 THEN -released_at ELSE next_check_at END ASC,
                        next_check_at ASC
                    LIMIT 1""",
                    (now,),
                )
            ).fetchone()
            return WatchlistItem(**dict(row)) if row else None

    async def get_watchlist_item(self, target_key: str) -> WatchlistItem | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (
                await db.execute("SELECT * FROM rss_watchlist WHERE target_key=?", (target_key,))
            ).fetchone()
            return WatchlistItem(**dict(row)) if row else None

    async def update_watchlist_check(
        self,
        target_key: str,
        checked_at: int,
        next_check_at: int,
        check_count: int,
        found_count: int,
        had_new_hit: bool,
    ) -> None:
        async with self._connect() as db:
            if had_new_hit:
                await db.execute(
                    """UPDATE rss_watchlist
                    SET last_checked_at=?, next_check_at=?, check_count=?, last_found_count=?, last_hit_at=?
                    WHERE target_key=?""",
                    (checked_at, next_check_at, check_count, found_count, checked_at, target_key),
                )
            else:
                await db.execute(
                    """UPDATE rss_watchlist
                    SET last_checked_at=?, next_check_at=?, check_count=?, last_found_count=?
                    WHERE target_key=?""",
                    (checked_at, next_check_at, check_count, found_count, target_key),
                )
            await db.commit()

    async def record_rss_results(
        self,
        item: WatchlistItem,
        results: list[SearchResult],
        now: int,
    ) -> int:
        """Inserta resultados en rss_items manteniendo discovered_at inmutable para guids ya vistos."""
        if not results:
            return 0
        await self.save_releases(results)
        new_count = 0
        async with self._connect() as db:
            # Cargar firmas (nombre, tamaño_100mb) ya presentes para este target_key para evitar
            # duplicados fantasma si otro peer comparte la misma carpeta con distinto cid/release_id.
            existing_rows = await (
                await db.execute(
                    """SELECT i.release_id, r.name, r.size
                    FROM rss_items i
                    JOIN releases r ON r.release_id = i.release_id
                    WHERE i.target_key = ?""",
                    (item.target_key,),
                )
            ).fetchall()
            existing_ids = {str(row[0]) for row in existing_rows}
            existing_sigs: dict[tuple[str, int], str] = {
                (str(row[1]).casefold().strip(), int(row[2]) // (100 * 1024 * 1024)): str(row[0])
                for row in existing_rows
            }
            for result in results:
                sig = (result.name.casefold().strip(), int(result.size) // (100 * 1024 * 1024))
                if result.release_id in existing_ids:
                    await db.execute(
                        "UPDATE rss_items SET last_seen_at=? WHERE release_id=?",
                        (now, result.release_id),
                    )
                elif sig in existing_sigs:
                    canonical_id = existing_sigs[sig]
                    await db.execute(
                        "UPDATE rss_items SET last_seen_at=? WHERE release_id=?",
                        (now, canonical_id),
                    )
                    # En carpetas/bundles sin TTH, migrar el origen al peer recién visto online
                    # sin cambiar el guid ni discovered_at (evita descargar desde un peer caído).
                    if result.source_cid and (result.download_via_filelist or result.selected_files or not result.tth):
                        await db.execute(
                            """UPDATE releases
                            SET source_cid=?, source_hub_url=?, source_path=?,
                                selected_files=?, download_via_filelist=?, availability=?
                            WHERE release_id=?""",
                            (
                                result.source_cid,
                                result.source_hub_url,
                                result.source_path,
                                json.dumps(result.selected_files),
                                int(result.download_via_filelist),
                                result.availability,
                                canonical_id,
                            ),
                        )
                else:
                    await db.execute(
                        """INSERT INTO rss_items
                        (release_id,target_key,category,imdb_id,tmdb_id,tvdb_id,season,episode,discovered_at,last_seen_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (
                            result.release_id,
                            item.target_key,
                            item.category,
                            item.imdb_id,
                            item.tmdb_id,
                            item.tvdb_id,
                            item.season,
                            item.episode,
                            now,
                            now,
                        ),
                    )
                    existing_ids.add(result.release_id)
                    existing_sigs[sig] = result.release_id
                    new_count += 1
            await db.commit()
        return new_count

    async def list_rss_items(
        self,
        category_family: str | list[str] | tuple[str, ...] | set[str],
        offset: int = 0,
        limit: int = 100,
    ) -> tuple[list[RssFeedItem], int]:
        families = [category_family] if isinstance(category_family, str) else sorted(set(category_family))
        if not families:
            return [], 0
        placeholders = ",".join("?" for _ in families)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            total_row = await (
                await db.execute(
                    f"""SELECT COUNT(*)
                    FROM rss_items i
                    JOIN releases r ON r.release_id = i.release_id
                    WHERE i.category IN ({placeholders})""",
                    tuple(families),
                )
            ).fetchone()
            total = int(total_row[0]) if total_row else 0
            if total == 0:
                return [], 0
            rows = await (
                await db.execute(
                    f"""SELECT r.*, i.target_key, i.category AS rss_category,
                              i.imdb_id, i.tmdb_id, i.tvdb_id, i.season, i.episode,
                              i.discovered_at, i.last_seen_at
                    FROM rss_items i
                    JOIN releases r ON r.release_id = i.release_id
                    WHERE i.category IN ({placeholders})
                    ORDER BY i.discovered_at DESC, r.size DESC, i.release_id ASC
                    LIMIT ? OFFSET ?""",
                    (*families, limit, offset),
                )
            ).fetchall()
            feed_items: list[RssFeedItem] = []
            for row in rows:
                res_data = {
                    k: row[k]
                    for k in (
                        "release_id",
                        "name",
                        "size",
                        "tth",
                        "item_type",
                        "source_id",
                        "query",
                        "source_name",
                        "source_path",
                        "source_cid",
                        "source_hub_url",
                        "download_via_filelist",
                    )
                }
                # En RSS, pubDate debe ser discovered_at (cuando apareció en el feed) para que
                # *arr no descarte archivos antiguos recién compartidos en el hub.
                res_data["published_at"] = int(row["discovered_at"])
                res_data["availability"] = row["availability"]
                res_data["languages"] = json.loads(row["languages"])
                res_data["selected_files"] = json.loads(row["selected_files"])
                feed_items.append(
                    RssFeedItem(
                        result=SearchResult(**res_data),
                        target_key=row["target_key"],
                        category=row["rss_category"],
                        imdb_id=row["imdb_id"],
                        tmdb_id=row["tmdb_id"],
                        tvdb_id=row["tvdb_id"],
                        season=row["season"],
                        episode=row["episode"],
                        discovered_at=int(row["discovered_at"]),
                        last_seen_at=int(row["last_seen_at"]),
                    )
                )
            return feed_items, total

    async def prune_old_rss_items(self, retention_days: int) -> int:
        cutoff = int(time.time()) - retention_days * 86400
        async with self._connect() as db:
            cur = await db.execute("DELETE FROM rss_items WHERE last_seen_at < ?", (cutoff,))
            await db.commit()
            return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    async def rss_stats(self) -> dict[str, int]:
        async with self._connect() as db:
            wl = await (await db.execute("SELECT COUNT(*) FROM rss_watchlist")).fetchone()
            items = await (await db.execute("SELECT COUNT(*) FROM rss_items")).fetchone()
            fcache = await (await db.execute("SELECT COUNT(*) FROM inspected_folder_cache")).fetchone()
            return {
                "watchlist": int(wl[0]) if wl else 0,
                "rss_items": int(items[0]) if items else 0,
                "folder_cache": int(fcache[0]) if fcache else 0,
            }

    # --- Persistent Season Folder Inspection Cache (prevents repeated partial filelists) ---

    async def get_cached_folder_inspection(
        self,
        cid: str,
        folder_path: str,
        season: int,
        folder_size: int,
        folder_files: int,
        folder_dirs: int,
        max_age_seconds: int = DEFAULT_FOLDER_CACHE_TTL_SECONDS,
    ) -> tuple[bool, str, dict | None]:
        """Devuelve (hit, status, result_dict) si la carpeta no ha cambiado desde la última inspección."""
        cache_key = f"{cid}|{folder_path}|{season}"
        # Para peers sin tamaño recursivo (0 B, p. ej. carpetas tipo Issue #19), revalidar tras 24h máximo.
        is_unknown_meta = folder_size == 0
        effective_ttl = min(max_age_seconds, 86400) if is_unknown_meta else max_age_seconds
        cutoff = int(time.time()) - effective_ttl
        async with self._connect() as db:
            row = await (
                await db.execute(
                    """SELECT folder_size, folder_files, folder_dirs, status, result_json, updated_at
                    FROM inspected_folder_cache WHERE cache_key=?""",
                    (cache_key,),
                )
            ).fetchone()
            if not row:
                return False, "", None
            if int(row[5]) < cutoff:
                return False, "", None
            if int(row[0]) != folder_size or int(row[1]) != folder_files or int(row[2]) != folder_dirs:
                return False, "", None
            status = str(row[3])
            result_dict = json.loads(row[4]) if row[4] else None
            return True, status, result_dict

    async def save_cached_folder_inspection(
        self,
        cid: str,
        folder_path: str,
        season: int,
        folder_size: int,
        folder_files: int,
        folder_dirs: int,
        status: str,
        result_dict: dict | None,
    ) -> None:
        cache_key = f"{cid}|{folder_path}|{season}"
        now = int(time.time())
        async with self._connect() as db:
            await db.execute(
                """INSERT INTO inspected_folder_cache
                (cache_key,folder_size,folder_files,folder_dirs,status,result_json,updated_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    folder_size=excluded.folder_size,
                    folder_files=excluded.folder_files,
                    folder_dirs=excluded.folder_dirs,
                    status=excluded.status,
                    result_json=excluded.result_json,
                    updated_at=excluded.updated_at""",
                (
                    cache_key,
                    folder_size,
                    folder_files,
                    folder_dirs,
                    status,
                    json.dumps(result_dict) if result_dict is not None else None,
                    now,
                ),
            )
            await db.commit()

    async def prune_folder_cache(self, max_age_seconds: int = DEFAULT_FOLDER_CACHE_TTL_SECONDS) -> int:
        cutoff = int(time.time()) - max_age_seconds
        async with self._connect() as db:
            cur = await db.execute("DELETE FROM inspected_folder_cache WHERE updated_at < ?", (cutoff,))
            await db.commit()
            return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    async def record_rss_search_event(self, searched_at: int | None = None) -> None:
        ts = int(time.time()) if searched_at is None else searched_at
        cutoff = ts - 86400
        async with self._connect() as db:
            await db.execute("INSERT INTO rss_budget_log(searched_at) VALUES(?)", (ts,))
            await db.execute("DELETE FROM rss_budget_log WHERE searched_at < ?", (cutoff,))
            await db.commit()

    async def rss_budget_counts(self, now: int | None = None) -> tuple[int, int]:
        ts = int(time.time()) if now is None else now
        cutoff_hour = ts - 3600
        cutoff_day = ts - 86400
        async with self._connect() as db:
            r_hour = await (
                await db.execute("SELECT COUNT(*) FROM rss_budget_log WHERE searched_at >= ?", (cutoff_hour,))
            ).fetchone()
            r_day = await (
                await db.execute("SELECT COUNT(*) FROM rss_budget_log WHERE searched_at >= ?", (cutoff_day,))
            ).fetchone()
            return (int(r_hour[0]) if r_hour else 0), (int(r_day[0]) if r_day else 0)
