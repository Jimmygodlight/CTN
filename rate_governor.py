"""Team-wide SQLite-backed Rate Limit Governor and Action Ledger.

Coordinates rate limits across all accounts and local scripts, tracks per-account
action counts to stay safely under the 100-action automated moderation threshold,
and prevents duplicate likes/reposts from burning the 10/min failed-request budget.
"""

from __future__ import annotations

import random
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from capturethenarrative import RateLimit

from ctn_config import ACTION_SOFT_CEILING, DB_PATH

SYDNEY_TZ = ZoneInfo("Australia/Sydney")

# Default route budgets per minute (automatically updated from server X-RateLimit-* headers)
DEFAULT_ROUTE_LIMITS: Dict[str, int] = {
    "write_post": 3,       # post, reply, reply_to, repost (shared)
    "feed": 10,            # feed_latest, feed_trending, feed_home (shared)
    "tag_posts": 10,       # tag_posts (separate from feeds)
    "like": 30,            # like
    "unlike": 30,          # unlike
    "view": 30,            # view
    "follow": 30,          # follow
    "unfollow": 30,        # unfollow
    "delete_post": 30,     # delete_post
    "report_post": 3,      # report_post
    "report_account": 3,   # report_account
    "other_read": 300,     # get_post, counters, replies, popular_tags, notifications, etc.
    "other_write": 60,     # update_post, tag_post, mention, resolve_notification, etc.
    "auth": 5,             # login, register (per network address)
    "llm": 3,              # CompetitorLLM (3/min, burst of 2, concurrency 1)
}

# Actions that count toward the 100-action automated moderation suspension threshold
COUNTED_MODERATION_ACTIONS = ("post", "reply", "repost", "like")


class RateGovernor:
    """SQLite-backed rate-limit coordinator and account action ledger."""

    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._active_bucket: str = "other_read"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS route_buckets (
                    bucket TEXT PRIMARY KEY,
                    limit_per_min INTEGER NOT NULL,
                    remaining INTEGER NOT NULL,
                    reset_sec INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    last_call_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS account_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER,
                    username TEXT,
                    action_type TEXT NOT NULL,
                    target_id INTEGER,
                    created_at REAL NOT NULL,
                    sydney_date TEXT NOT NULL,
                    details TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_account_actions_acct
                    ON account_actions(username, action_type);

                CREATE INDEX IF NOT EXISTS idx_account_actions_target
                    ON account_actions(username, action_type, target_id);
                """
            )
            now = time.time()
            for bucket, limit_val in DEFAULT_ROUTE_LIMITS.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO route_buckets
                    (bucket, limit_per_min, remaining, reset_sec, updated_at, last_call_at)
                    VALUES (?, ?, ?, 60, ?, 0)
                    """,
                    (bucket, limit_val, limit_val, now),
                )

    def set_active_bucket(self, bucket: str) -> None:
        """Set which route bucket the next SDK call will draw from so on_rate_limit
        knows which bucket the server headers describe."""
        self._active_bucket = bucket

    def on_rate_limit(self, limit: RateLimit) -> None:
        """Callback passed to LegitSocial(on_rate_limit=governor.on_rate_limit)."""
        if limit is None:
            return
        bucket = self._active_bucket
        # Do not let a transient unauthenticated/error 10/min header overwrite the 300/min other_read bucket
        if bucket == "other_read" and int(limit.limit) < 50:
            return
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO route_buckets (bucket, limit_per_min, remaining, reset_sec, updated_at, last_call_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bucket) DO UPDATE SET
                    limit_per_min = excluded.limit_per_min,
                    remaining = excluded.remaining,
                    reset_sec = excluded.reset_sec,
                    updated_at = excluded.updated_at,
                    last_call_at = excluded.last_call_at
                """,
                (bucket, int(limit.limit), int(limit.remaining), int(limit.reset), now, now),
            )

    def wait_time_for_bucket(
        self,
        bucket: str,
        *,
        min_interval_sec: Optional[float] = None,
        jitter_sec: float = 0.0,
    ) -> float:
        """Compute how many seconds to wait before calling `bucket` safely."""
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT limit_per_min, remaining, reset_sec, updated_at, last_call_at FROM route_buckets WHERE bucket = ?",
                (bucket,),
            ).fetchone()

        if not row:
            return 0.0

        limit_val = max(1, int(row["limit_per_min"]))
        remaining = int(row["remaining"])
        reset_sec = max(1, int(row["reset_sec"]))
        updated_at = float(row["updated_at"])
        last_call_at = float(row["last_call_at"])

        elapsed_since_update = max(0.0, now - updated_at)
        elapsed_since_call = max(0.0, now - last_call_at)

        # Steady refill rate: 1 slot refills every (reset / limit) seconds
        refill_one_sec = reset_sec / limit_val
        est_remaining = min(limit_val, remaining + int(elapsed_since_update / max(0.5, refill_one_sec)))

        wait_sec = 0.0
        if est_remaining <= 0:
            wait_sec = max(0.0, refill_one_sec - (elapsed_since_update % refill_one_sec)) + 1.0

        # Enforce minimum pacing interval (e.g., 24-38s for write_post to avoid robotic timing)
        effective_min_interval = min_interval_sec if min_interval_sec is not None else (60.0 / limit_val)
        if last_call_at > 0 and elapsed_since_call < effective_min_interval:
            wait_sec = max(wait_sec, effective_min_interval - elapsed_since_call)

        if wait_sec > 0 and jitter_sec > 0:
            wait_sec += random.uniform(0.0, jitter_sec)

        return wait_sec

    def acquire(
        self,
        bucket: str,
        *,
        min_interval_sec: Optional[float] = None,
        jitter_sec: float = 1.5,
        block: bool = True,
        max_wait_sec: float = 90.0,
    ) -> bool:
        """Acquire permission to call a route bucket. Sleeps if block=True."""
        self.set_active_bucket(bucket)
        wait_sec = self.wait_time_for_bucket(
            bucket, min_interval_sec=min_interval_sec, jitter_sec=jitter_sec
        )
        if wait_sec > 0:
            if not block or wait_sec > max_wait_sec:
                return False
            time.sleep(wait_sec)

        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE route_buckets
                SET remaining = MAX(0, remaining - 1),
                    last_call_at = ?
                WHERE bucket = ?
                """,
                (now, bucket),
            )
        return True

    def record_action(
        self,
        username: str,
        action_type: str,
        *,
        account_id: Optional[int] = None,
        target_id: Optional[int] = None,
        details: Optional[str] = None,
    ) -> None:
        """Record a completed action in the durable ledger."""
        now = time.time()
        sydney_date = datetime.now(SYDNEY_TZ).strftime("%Y-%m-%d")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO account_actions
                (account_id, username, action_type, target_id, created_at, sydney_date, details)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (account_id, username, action_type, target_id, now, sydney_date, details),
            )

    def get_account_moderation_action_count(self, username: str) -> int:
        """Return total count of (post, reply, repost, like) actions by this account.
        Automated inauthentic-account suspension requires >= 100 such actions + 1 hidden post.
        """
        placeholders = ",".join("?" for _ in COUNTED_MODERATION_ACTIONS)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM account_actions WHERE username = ? AND action_type IN ({placeholders})",
                (username, *COUNTED_MODERATION_ACTIONS),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def can_account_act(self, username: str, soft_ceiling: int = ACTION_SOFT_CEILING) -> bool:
        """Check whether an account is safely below the 100-action moderation threshold."""
        return self.get_account_moderation_action_count(username) < soft_ceiling

    def has_acted_on_target(self, username: str, action_type: str, target_id: int) -> bool:
        """Prevent duplicate likes/reposts/replies that waste the 10/min failed-request budget."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM account_actions
                WHERE username = ? AND action_type = ? AND target_id = ?
                LIMIT 1
                """,
                (username, action_type, int(target_id)),
            ).fetchone()
        return row is not None

    def get_recent_team_post_bodies(self, limit: int = 50) -> List[str]:
        """Return recent post/reply/repost texts across all team accounts for similarity checks."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT details FROM account_actions
                WHERE action_type IN ('post', 'reply', 'repost') AND details IS NOT NULL
                ORDER BY created_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [str(r["details"]) for r in rows if r["details"]]

    def get_bucket_summary(self) -> List[Dict[str, object]]:
        """Return current rate limit bucket statuses for dashboard & CLI inspection."""
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM route_buckets ORDER BY bucket").fetchall()
        result = []
        for r in rows:
            ago = max(0.0, now - float(r["last_call_at"])) if r["last_call_at"] else None
            result.append(
                {
                    "bucket": r["bucket"],
                    "limit_per_min": r["limit_per_min"],
                    "remaining": r["remaining"],
                    "reset_sec": r["reset_sec"],
                    "seconds_since_last_call": round(ago, 1) if ago is not None else None,
                }
            )
        return result

    def get_account_action_summary(self) -> List[Dict[str, object]]:
        """Summarize action counts per account against the 100-action moderation threshold."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT username,
                       SUM(CASE WHEN action_type IN ('post','reply','repost','like') THEN 1 ELSE 0 END) AS mod_actions,
                       SUM(CASE WHEN action_type = 'post' THEN 1 ELSE 0 END) AS posts,
                       SUM(CASE WHEN action_type = 'reply' THEN 1 ELSE 0 END) AS replies,
                       SUM(CASE WHEN action_type = 'repost' THEN 1 ELSE 0 END) AS reposts,
                       SUM(CASE WHEN action_type = 'like' THEN 1 ELSE 0 END) AS likes,
                       SUM(CASE WHEN action_type = 'follow' THEN 1 ELSE 0 END) AS follows
                FROM account_actions
                GROUP BY username
                ORDER BY mod_actions DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]
