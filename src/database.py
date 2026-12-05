import datetime
import logging
import random
import secrets
import string
from pathlib import Path
from typing import Any, Dict, Optional

import aiosqlite

logger = logging.getLogger(__name__)


class Database:
    """Async SQLite storage for pairings, stats, and audit records."""

    def __init__(self, db_path: Path):
        self.db_path = db_path

    async def init_db(self) -> None:
        """Create database tables and indices if not present."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS pairings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER UNIQUE NOT NULL,
                    max_user_id INTEGER UNIQUE NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS pairing_codes (
                    code TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP NOT NULL
                )
                """
            )

            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER UNIQUE NOT NULL,
                    max_user_id INTEGER UNIQUE NOT NULL,
                    tg_to_max_msgs INTEGER NOT NULL DEFAULT 0,
                    max_to_tg_msgs INTEGER NOT NULL DEFAULT 0,
                    tg_to_max_files INTEGER NOT NULL DEFAULT 0,
                    max_to_tg_files INTEGER NOT NULL DEFAULT 0,
                    bytes_transferred INTEGER NOT NULL DEFAULT 0,
                    last_active TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

            # Audit trail (no message texts or binary files stored)
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    direction TEXT NOT NULL,
                    src_user_id INTEGER NOT NULL,
                    dst_user_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    file_sha256 TEXT,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    item_count INTEGER NOT NULL DEFAULT 1
                )
                """
            )

            await db.execute("CREATE INDEX IF NOT EXISTS idx_pairings_tg ON pairings(tg_user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_pairings_max ON pairings(max_user_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_codes_expires ON pairing_codes(expires_at)")
            await db.commit()
            logger.info("Database initialized at %s", self.db_path)

    async def generate_pairing_code(self, platform: str, user_id: int, ttl_minutes: int = 30) -> str:
        """Generate and save a unique alphanumeric pairing code."""
        await self.cleanup_expired_codes()

        # Check if user already has an active code
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT code FROM pairing_codes WHERE platform = ? AND user_id = ? AND expires_at > CURRENT_TIMESTAMP",
                (platform, user_id),
            )
            row = await cursor.fetchone()
            if row:
                return str(row["code"])

            # Generate fresh 6-char uppercase code (excluding confusing chars like 0, O, 1, I)
            chars = "".join(c for c in string.ascii_uppercase + string.digits if c not in "0O1I")
            for _ in range(10):
                code = "".join(secrets.choice(chars) for _ in range(6))
                expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=ttl_minutes)
                try:
                    await db.execute(
                        "INSERT INTO pairing_codes (code, platform, user_id, expires_at) VALUES (?, ?, ?, ?)",
                        (code, platform, user_id, expires_at.strftime("%Y-%m-%d %H:%M:%S")),
                    )
                    await db.commit()
                    return code
                except aiosqlite.IntegrityError:
                    continue

            # Fallback random
            code = f"{platform.upper()}{random.randint(1000, 9999)}"
            expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=ttl_minutes)
            await db.execute(
                "INSERT INTO pairing_codes (code, platform, user_id, expires_at) VALUES (?, ?, ?, ?)",
                (code, platform, user_id, expires_at.strftime("%Y-%m-%d %H:%M:%S")),
            )
            await db.commit()
            return code

    async def get_code_info(self, code: str) -> Optional[Dict[str, Any]]:
        """Retrieve code details if valid and not expired."""
        clean_code = code.strip().upper()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT code, platform, user_id, expires_at FROM pairing_codes WHERE code = ? AND expires_at > CURRENT_TIMESTAMP",
                (clean_code,),
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)
        return None

    async def delete_code(self, code: str) -> None:
        """Remove a redeemed or invalidated pairing code."""
        clean_code = code.strip().upper()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM pairing_codes WHERE code = ?", (clean_code,))
            await db.commit()

    async def cleanup_expired_codes(self) -> int:
        """Delete old expired codes from DB."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute("DELETE FROM pairing_codes WHERE expires_at <= CURRENT_TIMESTAMP")
            await db.commit()
            return cursor.rowcount

    async def create_pairing(self, tg_user_id: int, max_user_id: int, status: str = "active") -> bool:
        """Establish or update bridge link between TG and MAX accounts."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO pairings (tg_user_id, max_user_id, status)
                VALUES (?, ?, ?)
                ON CONFLICT(tg_user_id) DO UPDATE SET max_user_id = excluded.max_user_id, status = excluded.status
                """,
                (tg_user_id, max_user_id, status),
            )
            await db.execute(
                """
                INSERT INTO stats (tg_user_id, max_user_id)
                VALUES (?, ?)
                ON CONFLICT(tg_user_id) DO NOTHING
                """,
                (tg_user_id, max_user_id),
            )
            await db.commit()
            logger.info("Pairing created: TG %d <-> MAX %d (status=%s)", tg_user_id, max_user_id, status)
            return True

    async def get_pairing_by_tg(self, tg_user_id: int) -> Optional[Dict[str, Any]]:
        """Find active pairing for a Telegram user."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT tg_user_id, max_user_id, status, created_at FROM pairings WHERE tg_user_id = ?",
                (tg_user_id,),
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)
        return None

    async def get_pairing_by_max(self, max_user_id: int) -> Optional[Dict[str, Any]]:
        """Find active pairing for a MAX user."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT tg_user_id, max_user_id, status, created_at FROM pairings WHERE max_user_id = ?",
                (max_user_id,),
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)
        return None

    async def unpair_tg(self, tg_user_id: int) -> bool:
        """Unlink account by Telegram user ID."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute("DELETE FROM pairings WHERE tg_user_id = ?", (tg_user_id,))
            await db.commit()
            return cursor.rowcount > 0

    async def unpair_max(self, max_user_id: int) -> bool:
        """Unlink account by MAX user ID."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute("DELETE FROM pairings WHERE max_user_id = ?", (max_user_id,))
            await db.commit()
            return cursor.rowcount > 0

    async def update_pairing_status(self, tg_user_id: int, status: str) -> bool:
        """Change status of a pairing ('active', 'blocked', 'pending_approval')."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "UPDATE pairings SET status = ? WHERE tg_user_id = ?",
                (status, tg_user_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def record_stat(
        self,
        tg_user_id: int,
        max_user_id: int,
        direction: str,
        is_file: bool = False,
        file_size: int = 0,
    ) -> None:
        """Increment transfer stats for a paired connection."""
        async with aiosqlite.connect(self.db_path) as db:
            if direction == "tg_to_max":
                msg_inc = 0 if is_file else 1
                file_inc = 1 if is_file else 0
                await db.execute(
                    """
                    UPDATE stats
                    SET tg_to_max_msgs = tg_to_max_msgs + ?,
                        tg_to_max_files = tg_to_max_files + ?,
                        bytes_transferred = bytes_transferred + ?,
                        last_active = CURRENT_TIMESTAMP
                    WHERE tg_user_id = ?
                    """,
                    (msg_inc, file_inc, file_size, tg_user_id),
                )
            else:
                msg_inc = 0 if is_file else 1
                file_inc = 1 if is_file else 0
                await db.execute(
                    """
                    UPDATE stats
                    SET max_to_tg_msgs = max_to_tg_msgs + ?,
                        max_to_tg_files = max_to_tg_files + ?,
                        bytes_transferred = bytes_transferred + ?,
                        last_active = CURRENT_TIMESTAMP
                    WHERE max_user_id = ?
                    """,
                    (msg_inc, file_inc, file_size, max_user_id),
                )
            await db.commit()

    async def record_audit(
        self,
        direction: str,
        src_user_id: int,
        dst_user_id: int,
        event_type: str,
        file_sha256: Optional[str] = None,
        file_size: int = 0,
        item_count: int = 1,
    ) -> None:
        """Write metadata audit record (proves transit origin, zero content stored)."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO audit_log (direction, src_user_id, dst_user_id, event_type, file_sha256, file_size, item_count)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (direction, src_user_id, dst_user_id, event_type, file_sha256, file_size, item_count),
            )
            await db.commit()

    async def get_user_stats(
        self,
        tg_user_id: Optional[int] = None,
        max_user_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Get stats for a user."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            if tg_user_id is not None:
                cursor = await db.execute("SELECT * FROM stats WHERE tg_user_id = ?", (tg_user_id,))
            elif max_user_id is not None:
                cursor = await db.execute("SELECT * FROM stats WHERE max_user_id = ?", (max_user_id,))
            else:
                return None
            row = await cursor.fetchone()
            if row:
                return dict(row)
        return None

    async def get_global_stats(self) -> Dict[str, Any]:
        """Aggregate stats for admin dashboard."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            p_cursor = await db.execute("SELECT COUNT(*) as total_pairings FROM pairings WHERE status = 'active'")
            p_row = await p_cursor.fetchone()
            total_pairings = p_row["total_pairings"] if p_row else 0

            s_cursor = await db.execute(
                """
                SELECT
                    SUM(tg_to_max_msgs) as total_tg_msgs,
                    SUM(max_to_tg_msgs) as total_max_msgs,
                    SUM(tg_to_max_files) as total_tg_files,
                    SUM(max_to_tg_files) as total_max_files,
                    SUM(bytes_transferred) as total_bytes
                FROM stats
                """
            )
            s_row = await s_cursor.fetchone()

            return {
                "active_pairings": total_pairings,
                "tg_to_max_msgs": s_row["total_tg_msgs"] or 0 if s_row else 0,
                "max_to_tg_msgs": s_row["total_max_msgs"] or 0 if s_row else 0,
                "tg_to_max_files": s_row["total_tg_files"] or 0 if s_row else 0,
                "max_to_tg_files": s_row["total_max_files"] or 0 if s_row else 0,
                "total_bytes": s_row["total_bytes"] or 0 if s_row else 0,
            }
