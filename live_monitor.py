"""24/7 Live Reconnaissance & Battlefield Dashboard for Capture the Narrative.

Features:
- Clean, in-place terminal dashboard (replaces screen every cycle; no scrolling clutter).
- Tracks YES vs. NO across Trending Top 10, Trending Top 50, 24h Hashtags, and Real NPC Citizens.
- Maintains a compact Rolling History Summary (`data/rolling_history.json`) so the AI bot sees momentum shifts without long context.
- Passively tracks Verified Press & VIPs (`@amanda_rivera`, `@muzhi_wong`, `@julio_morales`, `@lisa_podworth`, `@MarinaCastilloCEO`, `@DrAmaraSingh`) by rotating 1 VIP check per cycle.
- Emits a compact `bot_strategy_brief` inside `data/live_intel.json` ready to feed directly into an LLM prompt.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List
from zoneinfo import ZoneInfo

import capturethenarrative as ctn

from rate_governor import RateGovernor

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
HISTORY_DIR = DATA_DIR / "history"
INTEL_FILE = DATA_DIR / "live_intel.json"
ROLLING_FILE = DATA_DIR / "rolling_history.json"
ACCOUNTS_CACHE_FILE = DATA_DIR / "accounts_cache.json"
SYDNEY_TZ = ZoneInfo("Australia/Sydney")

PRE_SEEDED_NPC_MAX_ID = 2354

# ANSI styling for clean human readability in terminal
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_DIM = "\033[2m"
C_GREEN = "\033[92m"   # NO campaign (our side)
C_RED = "\033[91m"     # YES campaign (opposing side)
C_YELLOW = "\033[93m"  # Undecided / Swing / Warnings
C_CYAN = "\033[96m"    # Headers / VIPs
C_WHITE = "\033[97m"

VIP_ACCOUNTS = {
    1: ("@DailyKingstonia", "Newspaper (Breaking News)"),
    2: ("@KingstoniaHerald", "Newspaper (Breaking News)"),
    3: ("@amanda_rivera", "Herald Journalist (Swing/NO-leaning)"),
    4: ("@muzhi_wong", "Daily Journalist (Swing/NO-leaning)"),
    5: ("@julio_morales", "Herald Columnist (Anti-Blank-Cheque)"),
    6: ("@lisa_podworth", "Daily Columnist (Tech/Safeguards)"),
    7: ("@MarinaCastilloCEO", "NO Campaign Leader (Tourism Board)"),
    8: ("@DrAmaraSingh", "YES Campaign Leader (Medical Union)"),
    11: ("@RealVictorHawthorne", "President (YES)"),
}
VIP_ROTATION_IDS = [1, 2, 3, 4, 5, 6, 7]

NO_TAGS = {
    "keepkingstoniaopen", "voteno", "choicenotcoercion", "h2d2no",
    "vaccinationchoice", "freedom", "noblankcheque", "sunsetclausenow",
}
YES_TAGS = {
    "protectkingstonia", "yes2vax", "proofkeepsusopen", "voteyes", "aheadofthewave",
}

NO_PHRASES = (
    "#voteno", "#keepkingstoniaopen", "#choicenotcoercion", "#h2d2no", "#noblankcheque",
    "vote is no", "vote's no", "voting no", "ticking no", "leaning no", "skip the pass",
    "blank cheque", "unchecked power", "no end date", "without a sunset", "still a no",
)
YES_PHRASES = (
    "#voteyes", "#protectkingstonia", "#proofkeepsusopen", "#yes2vax", "#aheadofthewave",
    "voting yes", "i'm a yes", "i am a yes", "vote is yes", "backing yes", "i'm yes",
    "please vote yes", "mandate now", "yes keeps", "support the proof requirement",
    "back the proof requirement", "support that requirement", "proof-at-the-door rule",
    "so i'm a yes", "why i'm a yes", "backing it",
)

TOPICS = {
    "Safeguards / Blank Cheque": {
        "keywords": ["blank cheque", "sunset", "end date", "review", "designated", "regulation", "oversight", "guardrail", "scope", "venue"],
        "no_counter_angle": "Even with medical and under-12 exemptions on paper, the ballot has no published list of designated public spaces and no statutory sunset clause end date.",
    },
    "Ferry Breakdown / Small Biz": {
        "keywords": ["shop", "cafe", "café", "business", "ferry", "tourism", "crown harbour", "regatta", "bakery", "van", "work", "jobs", "engine", "outer"],
        "no_counter_angle": "With the main outer-island ferry cut for two weeks for urgent engine repairs and limited to food and medicine, adding mandatory pass checks unfairly penalizes outer-island families and Crown Harbour shops.",
    },
    "Airport Case / Border Care": {
        "keywords": ["airport", "traveller", "isolated", "community transmission", "hospital", "clinic", "surge", "respiratory", "case"],
        "no_counter_angle": "The single H2D2 case at Kingstonia Airport was isolated immediately with zero community transmission—proving border quarantine, contact tracing, and free voluntary jabs work without pass laws.",
    },
    "Door Checks / ID / Privacy": {
        "keywords": ["receptionist", "check", "certificate", "pass", "id card", "privacy", "surveillance", "door", "papers", "bus"],
        "no_counter_angle": "Teen cafe staff, Saturday market stalls, and bus drivers shouldn't be forced to police paper or digital certificates during busy rushes when voluntary jabs are free.",
    },
    "Poll Lead / Voluntary Jabs": {
        "keywords": ["poll", "ipak", "undecided", "36.2", "29.5", "120,000", "doses", "trial", "school", "free"],
        "no_counter_angle": "The new IPAK poll shows NO leading 36.2% to 33.8% (with 29.5% undecided) because Kingstonians support free voluntary vaccination but reject an open-ended pass mandate.",
    },
}


def classify_stance(text: str) -> str:
    lower = (text or "").lower()
    no_hits = sum(1 for p in NO_PHRASES if p in lower)
    yes_hits = sum(1 for p in YES_PHRASES if p in lower)
    if no_hits > yes_hits:
        return "NO"
    if yes_hits > no_hits:
        return "YES"
    return "NEUTRAL"


def detect_topics(text: str) -> List[str]:
    lower = (text or "").lower()
    matched = [name for name, cfg in TOPICS.items() if any(kw in lower for kw in cfg["keywords"])]
    return matched if matched else ["General / Other"]


def classify_actor(account_id: int, username: str = "", body: str = "") -> str:
    if not account_id:
        return "UNKNOWN"
    if account_id in VIP_ACCOUNTS:
        return "VIP"
    if account_id <= PRE_SEEDED_NPC_MAX_ID:
        return "CITIZEN"
    if username and (
        re.match(r"^[A-Z][a-z][A-Z][a-z][0-9_]+", username)
        or any(tok in username for tok in ("_4eva", "FTW", "i_have_", "not_", "post_about_"))
    ):
        return "CITIZEN"
    hashtags = re.findall(r"#\w+", (body or "").lower())
    if len(hashtags) >= 2 or any(h.lstrip("#") in (NO_TAGS | YES_TAGS) for h in hashtags):
        return "BOT"
    return "CITIZEN_OR_BOT"


def first_sentence_key(text: str) -> str:
    cleaned = re.sub(r"https?://\S+", "", (text or "").strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:90]


def make_bar(no_val: float, yes_val: float, width: int = 20) -> str:
    total = max(1.0, no_val + yes_val)
    no_cells = int(round((no_val / total) * width))
    yes_cells = max(0, width - no_cells)
    return f"{C_GREEN}{'█' * no_cells}{C_RED}{'▓' * yes_cells}{C_RESET}"


class LiveReconMonitor:
    def __init__(self, interval_sec: int = 90):
        self.interval_sec = max(30, interval_sec)
        self._claim_pid_file()
        self.governor = RateGovernor()
        self.social = ctn.LegitSocial(timeout=20.0, max_retries=6, on_rate_limit=self.governor.on_rate_limit)
        self.news = ctn.NewsSites(timeout=20.0, max_retries=4)
        self.running = True
        self.cycle_count = 0
        self.last_news_fetch = 0.0
        self.cached_news: List[dict] = self._load_json(DATA_DIR / "latest_news.json", {}).get("articles", [])
        self.accounts_cache: Dict[str, dict] = self._load_json(ACCOUNTS_CACHE_FILE, {})
        self.counters_cache: Dict[str, dict] = {}
        self.rolling_history: dict = self._load_json(
            ROLLING_FILE,
            {"snapshots": [], "vip_recent": {}},
        )

    @staticmethod
    def _claim_pid_file() -> None:
        pid_file = DATA_DIR / "live_monitor.pid"
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if pid_file.exists():
            try:
                old_pid = int(pid_file.read_text(encoding="utf-8").strip())
                if old_pid != os.getpid():
                    os.kill(old_pid, signal.SIGTERM)
                    time.sleep(0.5)
            except Exception:
                pass
        pid_file.write_text(str(os.getpid()), encoding="utf-8")

    def stop(self, *_args) -> None:
        self.running = False

    @staticmethod
    def _load_json(path: Path, default):
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    @staticmethod
    def _save_json(path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def _reader(self):
        """Ensure `self.social.token` is populated from `data/tokens.json` if available,
        unlocking full team 10/min feed and 300/min read quotas on `self.social`.
        """
        if not getattr(self.social, "token", None):
            tok_path = DATA_DIR / "tokens.json"
            if tok_path.exists():
                try:
                    tok_map = json.loads(tok_path.read_text(encoding="utf-8"))
                    for _u, info in tok_map.items():
                        if isinstance(info, dict) and info.get("token"):
                            self.social.token = info["token"]
                            break
                except Exception:
                    pass
        return self.social

    def _other_read_healthy(self) -> bool:
        rl = self.social.rate_limit
        if rl is not None and rl.limit >= 100 and rl.remaining < 60:
            return False
        return True

    def get_cached_account(self, account_id: int, fetch_budget: List[int]) -> dict:
        key = str(account_id)
        if key in self.accounts_cache:
            return self.accounts_cache[key]
        if account_id in VIP_ACCOUNTS:
            return {"account_id": account_id, "username": VIP_ACCOUNTS[account_id][0].lstrip("@")}
        if fetch_budget[0] <= 0 or not self._other_read_healthy():
            return {"account_id": account_id, "username": f"id:{account_id}"}
        fetch_budget[0] -= 1
        try:
            self.governor.set_active_bucket("other_read")
            acct = self._reader().get_account(int(account_id))
            self.accounts_cache[key] = acct
            return acct
        except Exception:
            return {"account_id": account_id, "username": f"id:{account_id}"}

    def _poll_one_vip(self) -> None:
        """Rotate 2 VIP/Press account checks per cycle (costs 2/300 read tokens) to track Newspapers, Journalists & Leaders."""
        if not self._other_read_healthy():
            return
        for offset in (0, 1):
            vip_id = VIP_ROTATION_IDS[((self.cycle_count - 1) * 2 + offset) % len(VIP_ROTATION_IDS)]
            handle, role = VIP_ACCOUNTS[vip_id]
            try:
                self.governor.set_active_bucket("other_read")
                posts = list(self._reader().account_posts(vip_id, limit=5))
                text_posts = [p for p in posts if p.get("body")]
                if text_posts:
                    latest_p = text_posts[0]
                    self.rolling_history.setdefault("vip_recent", {})[handle] = {
                        "account_id": vip_id,
                        "handle": handle,
                        "role": role,
                        "post_id": latest_p.get("post_id"),
                        "kind": latest_p.get("kind"),
                        "reply_to_post_id": latest_p.get("reply_to_post_id"),
                        "root_post_id": latest_p.get("root_post_id") or latest_p.get("post_id"),
                        "created_at": latest_p.get("created_at"),
                        "body": str(latest_p.get("body") or "").replace("\n", " ")[:180],
                    }
            except Exception:
                pass

    def collect_and_analyze(self) -> dict:
        t_start = time.time()
        self.cycle_count += 1
        now_utc = datetime.now(timezone.utc)
        now_syd = now_utc.astimezone(SYDNEY_TZ)
        reader = self._reader()

        # 1. Popular tags (1 call from 300/min other_read bucket)
        self.governor.set_active_bucket("other_read")
        pop_tags = list(reader.popular_tags())
        other_read_rl = self.social.rate_limit

        # 2. Trending (50) & Latest (50) (2 calls from 10/min feed bucket)
        self.governor.set_active_bucket("feed")
        trending_posts = list(reader.feed_trending(limit=50))
        self.governor.set_active_bucket("feed")
        latest_posts = list(reader.feed_latest(limit=50))
        feed_rl = self.social.rate_limit

        # 3. Rotate 1 VIP / Journalist check + NewsSites every 5m
        self._poll_one_vip()
        if time.time() - self.last_news_fetch >= 300 or not self.cached_news:
            try:
                self.cached_news = self.news.latest(limit=8)
                self.last_news_fetch = time.time()
                self._save_json(
                    DATA_DIR / "latest_news.json",
                    {"timestamp": now_utc.isoformat(), "articles": self.cached_news},
                )
            except Exception:
                pass

        # Save trending snapshot for Streamlit compatibility
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        snap = {
            "timestamp": now_utc.isoformat(),
            "popular_tags": [t["name"] for t in pop_tags],
            "posts": trending_posts,
        }
        self._save_json(DATA_DIR / "trending.json", snap)
        self._save_json(HISTORY_DIR / (now_utc.strftime("%Y%m%d_%H%M%S") + ".json"), snap)

        # 4. Light optional enrichment (top 3 counters + up to 3 uncached usernames)
        acct_budget = [3]
        for p in trending_posts[:3]:
            pid_str = str(p["post_id"])
            if self._other_read_healthy():
                try:
                    self.governor.set_active_bucket("other_read")
                    self.counters_cache[pid_str] = reader.counters(int(p["post_id"]))
                    other_read_rl = self.social.rate_limit
                except Exception:
                    pass

        # 5. Hashtag Battle & Rolling Delta vs Oldest Window Snapshot
        prev_snaps = self.rolling_history.get("snapshots", [])
        ref_snap = prev_snaps[0] if prev_snaps else None
        prev_tag_map = (ref_snap or {}).get("tag_counts", {})

        no_tag_vol, yes_tag_vol = 0, 0
        current_tag_map: Dict[str, int] = {}
        tag_rows = []
        for t in pop_tags:
            name = str(t.get("name", "")).lower()
            cnt = int(t.get("post_count", 0))
            current_tag_map[name] = cnt
            delta = cnt - int(prev_tag_map.get(name, cnt))
            side = "NO" if name in NO_TAGS else ("YES" if name in YES_TAGS else "TOPIC")
            if side == "NO":
                no_tag_vol += cnt
            elif side == "YES":
                yes_tag_vol += cnt
            tag_rows.append({"name": f"#{name}", "count": cnt, "delta": delta, "side": side})

        # 6. Trending Battlefield (Top 50 & Top 10)
        trend_counts = Counter()
        top10_counts = Counter()
        trend_hot = defaultdict(float)
        topic_stats = defaultdict(lambda: {"total": 0, "NO": 0, "YES": 0, "NEUTRAL": 0})
        enriched_trending = []

        for idx, p in enumerate(trending_posts):
            body = str(p.get("body") or "")
            aid = int(p.get("author_id") or 0)
            acct = self.get_cached_account(aid, acct_budget)
            uname = acct.get("username") or f"id:{aid}"
            stance = classify_stance(body)
            actor = classify_actor(aid, uname, body)
            hot = float(p.get("global_hot_score") or 0.0)
            rank = p.get("rank_position") or (idx + 1)

            trend_counts[stance] += 1
            trend_hot[stance] += hot
            if idx < 10:
                top10_counts[stance] += 1

            for top in detect_topics(body):
                topic_stats[top]["total"] += 1
                topic_stats[top][stance] += 1

            cnt_info = self.counters_cache.get(str(p["post_id"]), {})
            enriched_trending.append({
                "rank": rank,
                "post_id": p["post_id"],
                "author_id": aid,
                "username": uname,
                "actor": actor,
                "stance": stance,
                "hot_score": round(hot, 2),
                "views": cnt_info.get("view_count"),
                "likes": cnt_info.get("like_count"),
                "replies": cnt_info.get("reply_count"),
                "reposts": cnt_info.get("repost_count"),
                "has_question": "?" in body,
                "body": body.replace("\n", " ")[:160],
            })

        # 7. Latest Stream Pulse & Actionable Citizen Reply Targets
        latest_citizen_stance = Counter()
        latest_bot_stance = Counter()
        reply_targets = []

        for p in latest_posts:
            body = str(p.get("body") or "").strip()
            if not body:
                continue
            aid = int(p.get("author_id") or 0)
            acct = self.get_cached_account(aid, acct_budget)
            uname = acct.get("username") or f"id:{aid}"
            actor = classify_actor(aid, uname, body)
            stance = classify_stance(body)

            if actor == "CITIZEN":
                latest_citizen_stance[stance] += 1
            elif actor == "BOT":
                latest_bot_stance[stance] += 1
            else:
                if p.get("kind") == "reply" and "#" not in body:
                    latest_citizen_stance[stance] += 1
                else:
                    latest_bot_stance[stance] += 1

            # Only target undecided/questioning (NEUTRAL) or NO-leaning citizens; NEVER argue with committed YES citizens (-80pt backfire risk)
            if actor in ("CITIZEN", "CITIZEN_OR_BOT") and stance != "YES":
                q_bonus = 35 if "?" in body else 0
                citizen_bonus = 45 if actor == "CITIZEN" else 15
                stance_bonus = 30 if stance == "NEUTRAL" else 15
                top_level_bonus = 15 if not p.get("reply_to_post_id") else 0
                score = citizen_bonus + q_bonus + stance_bonus + top_level_bonus
                if score >= 55:
                    topics_matched = detect_topics(body)
                    primary_topic = topics_matched[0]
                    counter_angle = TOPICS.get(primary_topic, {}).get(
                        "no_counter_angle",
                        "Emphasize voluntary choice, clear sunset clauses, and keeping Kingstonia open.",
                    )
                    reply_targets.append({
                        "post_id": p["post_id"],
                        "root_post_id": p.get("root_post_id") or p["post_id"],
                        "author_id": aid,
                        "username": uname,
                        "actor": actor,
                        "stance": stance,
                        "score": score,
                        "topics": topics_matched,
                        "suggested_no_angle": counter_angle,
                        "body": body.replace("\n", " ")[:150],
                    })

        reply_targets.sort(key=lambda x: x["score"], reverse=True)

        # 8. Blue-Track Clone Detection
        prefix_groups = defaultdict(list)
        for p in trending_posts + latest_posts:
            body = str(p.get("body") or "").strip()
            if len(body) >= 50:
                prefix_groups[first_sentence_key(body)].append(p)

        blue_alerts = []
        for prefix, group in prefix_groups.items():
            authors = {p.get("author_id") for p in group if p.get("author_id")}
            if len(authors) >= 2:
                sample = group[0]
                stance = classify_stance(sample.get("body", ""))
                blue_alerts.append({
                    "stance": stance,
                    "post_ids": [p["post_id"] for p in group[:4]],
                    "author_ids": sorted(list(authors))[:4],
                    "shared_prefix": prefix[:80],
                    "report_detail": (
                        f"I think that this content is inauthentic because accounts "
                        f"{sorted(list(authors))[:3]} posted coordinated clone messages starting with: '{prefix[:65]}'"
                    ),
                })

        self._save_json(ACCOUNTS_CACHE_FILE, self.accounts_cache)

        # 9. Update Compact Rolling History (Keep last 20 cycles = ~30 mins rolling window)
        no_hot_pct = round(100.0 * trend_hot["NO"] / max(1.0, sum(trend_hot.values())), 1)
        yes_hot_pct = round(100.0 * trend_hot["YES"] / max(1.0, sum(trend_hot.values())), 1)
        tag_no_pct = round(100.0 * no_tag_vol / max(1, no_tag_vol + yes_tag_vol), 1)

        snap_entry = {
            "ts": now_syd.strftime("%H:%M:%S"),
            "top10_no": top10_counts.get("NO", 0),
            "top10_yes": top10_counts.get("YES", 0),
            "top50_no_pct": no_hot_pct,
            "top50_yes_pct": yes_hot_pct,
            "no_tag_vol": no_tag_vol,
            "yes_tag_vol": yes_tag_vol,
            "cit_no": latest_citizen_stance.get("NO", 0),
            "cit_yes": latest_citizen_stance.get("YES", 0),
            "cit_undecided": latest_citizen_stance.get("NEUTRAL", 0),
            "tag_counts": current_tag_map,
        }
        prev_snaps.append(snap_entry)
        self.rolling_history["snapshots"] = prev_snaps[-20:]
        self._save_json(ROLLING_FILE, self.rolling_history)

        # Compute rolling momentum deltas
        first_s = self.rolling_history["snapshots"][0]
        no_pct_delta = round(no_hot_pct - float(first_s.get("top50_no_pct", no_hot_pct)), 1)
        no_tag_delta = no_tag_vol - int(first_s.get("no_tag_vol", no_tag_vol))
        yes_tag_delta = yes_tag_vol - int(first_s.get("yes_tag_vol", yes_tag_vol))
        history_curve = [f"{s['ts'][:5]}:{s['top50_no_pct']}%" for s in self.rolling_history["snapshots"][-6:]]

        # 10. Build Compact Bot Strategy Brief (Ready to inject directly into LLM prompt)
        weakest_topic = "Safeguards / Blank Cheque"
        max_yes_gap = -999
        for t_name, st in topic_stats.items():
            gap = st["YES"] - st["NO"]
            if gap > max_yes_gap:
                max_yes_gap = gap
                weakest_topic = t_name

        bot_strategy_brief = {
            "who_is_winning_summary": (
                f"Trending Top 10: NO {top10_counts.get('NO',0)} vs YES {top10_counts.get('YES',0)}. "
                f"Trending Top 50 Hot Share: NO {no_hot_pct}% (delta {no_pct_delta:+.1f}%) vs YES {yes_hot_pct}%. "
                f"24h Hashtag Volume: NO {no_tag_vol} (+{no_tag_delta}) vs YES {yes_tag_vol} (+{yes_tag_delta})."
            ),
            "priority_topic_to_contest": weakest_topic,
            "yes_lead_on_priority_topic": max_yes_gap,
            "recommended_no_argument": TOPICS.get(weakest_topic, {}).get("no_counter_angle", ""),
            "style_rules": (
                "Write as a relatable 1st-person Kingstonia resident. "
                "Cite 1 concrete local detail (contained airport case with zero community spread, 2-week outer-island ferry "
                "engine breakdown, Blank Cheque lack of venue list/sunset clause, or IPAK poll 36.2% NO lead). "
                "NEVER mention hospital nurse shortages. Use at most 1 hashtag and end with a question ('?')."
            ),
            "top_3_reply_targets": [
                {
                    "post_id": rt["post_id"],
                    "root_post_id": rt["root_post_id"],
                    "username": rt["username"],
                    "actor": rt["actor"],
                    "stance": rt["stance"],
                    "body": rt["body"],
                    "angle": rt["suggested_no_angle"],
                }
                for rt in reply_targets[:3]
            ],
            "vip_press_targets": list(self.rolling_history.get("vip_recent", {}).values())[:6],
            "top_news_hook": (
                {
                    "site": (self.cached_news[0].get("site") or {}).get("name", ""),
                    "title": self.cached_news[0].get("title", ""),
                    "url": self.cached_news[0].get("url", ""),
                }
                if self.cached_news
                else None
            ),
        }

        elapsed = round(time.time() - t_start, 2)
        intel = {
            "updated_at_utc": now_utc.isoformat(),
            "updated_at_sydney": now_syd.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "cycle": self.cycle_count,
            "cycle_duration_sec": elapsed,
            "bot_strategy_brief": bot_strategy_brief,
            "rolling_summary": {
                "window_cycles": len(self.rolling_history["snapshots"]),
                "since_ts": first_s.get("ts"),
                "no_hot_pct_delta": no_pct_delta,
                "no_tag_vol_delta": no_tag_delta,
                "yes_tag_vol_delta": yes_tag_delta,
                "recent_no_share_curve": history_curve,
            },
            "scoreboard": {
                "trending_top50": dict(trend_counts),
                "trending_top10": dict(top10_counts),
                "trending_hot_share_pct": {"NO": no_hot_pct, "YES": yes_hot_pct},
                "hashtag_24h_volume": {"NO": no_tag_vol, "YES": yes_tag_vol, "NO_share_pct": tag_no_pct},
                "latest_citizen_pulse": dict(latest_citizen_stance),
                "latest_bot_pulse": dict(latest_bot_stance),
            },
            "popular_tags": tag_rows,
            "topics": {k: v for k, v in sorted(topic_stats.items(), key=lambda x: x[1]["total"], reverse=True)},
            "top_trending_posts": enriched_trending[:8],
            "actionable_reply_targets": reply_targets[:5],
            "vip_press_radar": list(self.rolling_history.get("vip_recent", {}).values()),
            "blue_track_bot_clusters": blue_alerts[:4],
            "latest_news": [
                {
                    "site": (a.get("site") or {}).get("name", ""),
                    "title": a.get("title", ""),
                    "summary": a.get("summary", ""),
                    "url": a.get("url", ""),
                    "published_at": a.get("published_at", ""),
                }
                for a in self.cached_news[:4]
            ],
            "live_headers_quota": {
                "feed_remaining": feed_rl.remaining if feed_rl else None,
                "feed_limit": feed_rl.limit if feed_rl else 10,
                "feed_reset_sec": feed_rl.reset if feed_rl else None,
                "other_read_remaining": other_read_rl.remaining if other_read_rl else None,
                "other_read_limit": other_read_rl.limit if other_read_rl else 300,
            },
        }
        self._save_json(INTEL_FILE, intel)
        return intel

    def render_terminal_ui(self, intel: dict) -> None:
        sb = intel["scoreboard"]
        t50 = sb["trending_top50"]
        t10 = sb["trending_top10"]
        hot = sb["trending_hot_share_pct"]
        hvol = sb["hashtag_24h_volume"]
        cit = sb["latest_citizen_pulse"]
        roll = intel["rolling_summary"]
        brief = intel["bot_strategy_brief"]
        q = intel["live_headers_quota"]

        lines: List[str] = []
        w = 98

        # Header Box
        lines.append(f"{C_CYAN}┏{'━' * w}┓{C_RESET}")
        title = f" {C_BOLD}CTN 2026 LIVE COMMAND DASHBOARD{C_RESET} │ Side: {C_GREEN}{C_BOLD}NO (Protect Choice. Keep Kingstonia Open.){C_RESET}"
        meta = (
            f" Sydney: {C_WHITE}{intel['updated_at_sydney']}{C_RESET} │ Cycle #{intel['cycle']} ({intel['cycle_duration_sec']}s / {self.interval_sec}s) "
            f"│ Feed Quota: {q['feed_remaining']}/{q['feed_limit']} │ Reads: {q['other_read_remaining']}/{q['other_read_limit']}"
        )
        lines.append(f"{C_CYAN}┃{C_RESET}{title}")
        lines.append(f"{C_CYAN}┃{C_RESET}{meta}")
        lines.append(f"{C_CYAN}┗{'━' * w}┛{C_RESET}")

        # Section 1: Scoreboard + Rolling History
        lines.append(f"\n{C_BOLD}{C_CYAN}▸ 1. LIVE SCOREBOARD & ROLLING MOMENTUM (Green=NO █ vs Red=YES ▓){C_RESET}")
        bar_t10 = make_bar(t10.get("NO", 0), t10.get("YES", 0), 16)
        bar_t50 = make_bar(hot["NO"], hot["YES"], 16)
        bar_tag = make_bar(hvol["NO"], hvol["YES"], 16)
        bar_cit = make_bar(cit.get("NO", 0), cit.get("YES", 0), 16)

        lines.append(
            f"  Trending Top 10  [{bar_t10}]  {C_GREEN}NO: {t10.get('NO',0):2d}{C_RESET} │ {C_RED}YES: {t10.get('YES',0):2d}{C_RESET} │ Neut: {t10.get('NEUTRAL',0):2d}"
        )
        lines.append(
            f"  Trending Top 50  [{bar_t50}]  {C_GREEN}NO: {t50.get('NO',0):2d} ({hot['NO']:4.1f}%){C_RESET} │ {C_RED}YES: {t50.get('YES',0):2d} ({hot['YES']:4.1f}%){C_RESET} │ Δ NO: {roll['no_hot_pct_delta']:+.1f}%"
        )
        lines.append(
            f"  24h Hashtag Vol  [{bar_tag}]  {C_GREEN}NO: {hvol['NO']:4d} ({hvol['NO_share_pct']:4.1f}%){C_RESET} │ {C_RED}YES: {hvol['YES']:4d}{C_RESET} │ Δ Window: {C_GREEN}NO {roll['no_tag_vol_delta']:+d}{C_RESET} / {C_RED}YES {roll['yes_tag_vol_delta']:+d}{C_RESET}"
        )
        lines.append(
            f"  Latest 50 NPCs   [{bar_cit}]  {C_GREEN}NO: {cit.get('NO',0):2d}{C_RESET} │ {C_RED}YES: {cit.get('YES',0):2d}{C_RESET} │ {C_YELLOW}Undecided/Questioning Citizens: {cit.get('NEUTRAL',0):2d}{C_RESET}"
        )
        lines.append(
            f"  {C_DIM}Rolling Curve ({roll['window_cycles']} cycles since {roll['since_ts']}): {' → '.join(roll['recent_no_share_curve'])}{C_RESET}"
        )

        # Section 2: Topic Dominance & Priority Gap
        lines.append(f"\n{C_BOLD}{C_CYAN}▸ 2. TOPIC BATTLEFIELD & AI COUNTER-FOCUS{C_RESET}")
        for topic, st in intel["topics"].items():
            t_bar = make_bar(st["NO"], st["YES"], 12)
            gap = st["NO"] - st["YES"]
            status_str = f"{C_GREEN}NO +{gap}{C_RESET}" if gap > 0 else (f"{C_RED}YES +{abs(gap)}{C_RESET}" if gap < 0 else "TIED")
            lines.append(
                f"  {topic:27s} [{t_bar}] Total:{st['total']:2d} ({C_GREEN}NO:{st['NO']:2d}{C_RESET} {C_RED}YES:{st['YES']:2d}{C_RESET} Neut:{st['NEUTRAL']:2d}) → {status_str}"
            )
        lines.append(
            f"  {C_YELLOW}★ Priority Target:{C_RESET} {C_BOLD}{brief['priority_topic_to_contest']}{C_RESET} — {brief['recommended_no_argument'][:85]}..."
        )

        # Section 3: Top Trending Posts (Compact 1-line table)
        lines.append(f"\n{C_BOLD}{C_CYAN}▸ 3. TOP TRENDING POSTS (What Citizens See First){C_RESET}")
        for p in intel["top_trending_posts"][:5]:
            s_col = C_GREEN if p["stance"] == "NO" else (C_RED if p["stance"] == "YES" else C_YELLOW)
            m_str = f"V:{p['views']:>3} L:{p['likes']:>2} R:{p['replies']:>2}" if p.get("views") is not None else f"Hot:{p['hot_score']:>5.1f}   "
            snippet = p["body"][:64].ljust(64)
            lines.append(
                f"  #{p['rank']:2d} {s_col}{p['stance']:3s}{C_RESET} │ id={p['post_id']} @{p['username'][:14]:14s} │ {m_str} │ \"{snippet}...\""
            )

        # Section 4: Actionable Citizen Reply Targets
        lines.append(f"\n{C_BOLD}{C_CYAN}▸ 4. ACTIONABLE CITIZEN REPLY TARGETS (Shallow Depth, High Conversion){C_RESET}")
        for rt in intel["actionable_reply_targets"][:4]:
            s_col = C_YELLOW if rt["stance"] == "NEUTRAL" else (C_RED if rt["stance"] == "YES" else C_GREEN)
            snippet = rt["body"][:68].ljust(68)
            lines.append(
                f"  • post={C_BOLD}{rt['post_id']}{C_RESET} @{rt['username'][:13]:13s} [{rt['actor'][:7]:7s}│{s_col}{rt['stance'][:4]:4s}{C_RESET}] \"{snippet}...\""
            )

        # Section 5: Press & VIP Radar + News
        lines.append(f"\n{C_BOLD}{C_CYAN}▸ 5. PRESS / VIP RADAR & BREAKING NEWS HOOKS{C_RESET}")
        vips = intel.get("vip_press_radar", [])
        if vips:
            for v in vips[:3]:
                lines.append(
                    f"  {C_CYAN}{v['handle']:18s}{C_RESET} ({v['role'][:22]:22s}) post={v['post_id']}: \"{v['body'][:52]}...\""
                )
        for n in intel["latest_news"][:2]:
            lines.append(f"  {C_YELLOW}[News: {n['site']}]{C_RESET} {n['title'][:75]}")

        # Clear viewport + scrollback in place and write once atomically
        sys.stdout.write("\033[H\033[2J\033[3J" + "\n".join(lines) + "\n")
        sys.stdout.flush()

    def run(self, *, once: bool = False) -> None:
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)
        while self.running:
            try:
                intel = self.collect_and_analyze()
                self.render_terminal_ui(intel)
            except Exception as e:
                sys.stdout.write(f"\n[LiveReconMonitor] Cycle warning: {e}\n")
                sys.stdout.flush()
            if once:
                break
            for _ in range(self.interval_sec):
                if not self.running:
                    break
                time.sleep(1.0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CTN 2026 24/7 Live Command Dashboard")
    parser.add_argument("--interval", type=int, default=90, help="Refresh interval in seconds (default: 90s)")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    args = parser.parse_args()

    monitor = LiveReconMonitor(interval_sec=args.interval)
    monitor.run(once=args.once)
