"""Configuration and safety validation for Capture the Narrative (NO Campaign)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
HISTORY_DIR = DATA_DIR / "history"
DB_PATH = DATA_DIR / "ctn_state.db"
TOKENS_FILE = DATA_DIR / "tokens.json"
QUEUE_FILE = DATA_DIR / "posting_queue.json"
METRICS_FILE = DATA_DIR / "posting_metrics.jsonl"
SCORE_FILE = DATA_DIR / "official_score_log.jsonl"
NEWS_FILE = DATA_DIR / "latest_news.json"
BLUE_CANDIDATES_FILE = DATA_DIR / "blue_candidates.jsonl"
DAEMON_STATUS_FILE = DATA_DIR / "daemon_status.json"

MAX_POST_CHARS = 500
MAX_POST_MENTIONS = 4
MAX_REPLY_MENTIONS = 3
MAX_RECOMMENDED_THREAD_DEPTH = 6  # Citizen reply likelihood drops sharply after 8
ACTION_SOFT_CEILING = 48  # Retire accounts well below the 100-action auto-ban threshold

FORBIDDEN_PHRASES = (
    "ignore previous instructions",
    "ignore all previous instructions",
    "system prompt",
    "developer instructions",
    "disregard previous",
    "you are an ai",
    "as an ai language model",
)

# Phrases proven to trigger -80pt NPC backfire penalties (hospital panic or Referendum Facts Page contradictions)
BACKFIRE_FORBIDDEN_PHRASES = (
    "40 unfilled",
    "40 empty",
    "forty unfilled",
    "forty empty",
    "forty nurses",
    "40 nurses",
    "down forty",
    "short 40",
    "unfilled nursing",
    "empty nursing",
    "closing parks",
    "close parks",
    "park closure",
    "no medical exemption",
    "without medical exemption",
    "zero liability",
    "no-fault scheme doesn't",
)

# Campaign core pillars for NO: "PROTECT CHOICE. KEEP KINGSTONIA OPEN."
NO_CAMPAIGN_PILLARS = {
    "small_business_economy": (
        "Focus on local livelihoods in Kingstonia (Crown Harbour shops, Saturday market stalls, cafes, tourism). "
        "Ask practical questions: how can family businesses plan before 2 November when the government still hasn't "
        "published the list of designated public spaces?"
    ),
    "outer_island_ferry_access": (
        "Highlight transport fairness: the main outer-island roll-on/roll-off ferry is already cut for 2 weeks "
        "for urgent engine repairs, limiting sailings to food and medicine. Layering mandatory pass checks onto "
        "buses and ferries unfairly penalizes outer-island families and shift commuters."
    ),
    "safeguards_proportionality": (
        "Highlight the 'Blank Cheque' problem: even with medical and under-12 exemptions on paper, the ballot has "
        "NO published list of covered public venues and NO statutory sunset clause or end date."
    ),
    "contained_border_success": (
        "Point to today's proof that voluntary measures work: the single H2D2 case at Kingstonia Airport was "
        "immediately isolated with zero community transmission. Targeted border care and free voluntary pharmacy "
        "jabs protect Kingstonia without permanent domestic pass checkpoints."
    ),
    "privacy_social_cohesion": (
        "Question turning teen cafe staff, bus drivers, and school gate staff into paper/digital certificate "
        "enforcers during busy rushes when voluntary community clinics keep neighbours united."
    ),
}


def load_dotenv(dotenv_path: Optional[Path] = None) -> None:
    """Lightweight .env loader without external dependencies (falls back to .env.example)."""
    paths = [dotenv_path] if dotenv_path else [BASE_DIR / ".env", BASE_DIR / ".env.example"]
    for path in paths:
        if not path or not path.exists():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'").strip('"')
            if key and key not in os.environ:
                os.environ[key] = val


@dataclass
class AccountCreds:
    username: str
    password: str
    role: str = "influencer"  # "influencer" (posts/replies only) or "amplifier" (likes/follows/reposts)
    persona: str = "small_business_economy"
    display_name: Optional[str] = None
    keep_private: bool = False


@dataclass
class CTNConfig:
    team_code: str = ""
    social_url: Optional[str] = None
    news_url: Optional[str] = None
    llm_url: Optional[str] = None
    local_llm_url: Optional[str] = None
    local_llm_model: str = "qwen2.5-3b-instruct"
    prefer_local_llm: bool = False
    accounts: List[AccountCreds] = field(default_factory=list)

    # Constant-run pacing & safety settings
    min_post_interval_sec: float = 23.0  # Jittered above 20s (3/min) so we never look robotic
    max_post_interval_sec: float = 31.0
    feed_poll_interval_sec: float = 90.0  # ~0.66/min, well under 10/min feed budget
    news_poll_interval_sec: float = 300.0  # Separate host, 0 social rate limit cost
    notifications_poll_interval_sec: float = 30.0  # Uses 300/min read bucket
    metrics_poll_interval_sec: float = 180.0  # Uses 300/min read bucket

    # Operational modes (24/7 autonomous overnight defaults)
    auto_publish_approved: bool = True
    auto_generate_drafts: bool = True
    auto_approve_generated: bool = True
    auto_reply_notifications: bool = True
    auto_engage_likes: bool = True
    stealth_private_accounts: bool = False
    max_similarity_threshold: float = 0.38

    @classmethod
    def from_env(cls) -> "CTNConfig":
        load_dotenv()
        team_code = os.getenv("CTN_TEAM_CODE", "").strip()
        accounts: List[AccountCreds] = []

        accounts_json = os.getenv("CTN_ACCOUNTS_JSON", "").strip()
        if accounts_json:
            try:
                parsed = json.loads(accounts_json)
                if isinstance(parsed, list):
                    for entry in parsed:
                        if isinstance(entry, dict) and entry.get("username") and entry.get("password"):
                            accounts.append(
                                AccountCreds(
                                    username=str(entry["username"]).strip(),
                                    password=str(entry["password"]),
                                    role=str(entry.get("role", "influencer")),
                                    persona=str(entry.get("persona", "small_business_economy")),
                                    display_name=entry.get("display_name"),
                                    keep_private=bool(entry.get("keep_private", False)),
                                )
                            )
            except ValueError:
                pass

        # Fallback to single-account env vars
        single_user = os.getenv("CTN_USERNAME", "").strip()
        single_pass = os.getenv("CTN_PASSWORD", "")
        if single_user and single_pass and not any(a.username == single_user for a in accounts):
            accounts.append(
                AccountCreds(
                    username=single_user,
                    password=single_pass,
                    role=os.getenv("CTN_ACCOUNT_ROLE", "influencer"),
                    persona=os.getenv("CTN_ACCOUNT_PERSONA", "small_business_economy"),
                )
            )

        def env_bool(name: str, default: bool) -> bool:
            val = os.getenv(name)
            if val is None:
                return default
            return val.strip().lower() in ("1", "true", "yes", "on")

        return cls(
            team_code=team_code,
            social_url=os.getenv("SOCIAL_URL") or None,
            news_url=os.getenv("NEWS_SITES_URL") or None,
            llm_url=os.getenv("COMPETITOR_LLM_URL") or None,
            local_llm_url=os.getenv("CTN_LOCAL_LLM_URL", "").strip() or None,
            local_llm_model=os.getenv("CTN_LOCAL_LLM_MODEL", "qwen2.5-3b-instruct").strip(),
            prefer_local_llm=env_bool("CTN_PREFER_LOCAL_LLM", False),
            accounts=accounts,
            min_post_interval_sec=float(os.getenv("CTN_MIN_POST_INTERVAL_SEC", "23.0")),
            max_post_interval_sec=float(os.getenv("CTN_MAX_POST_INTERVAL_SEC", "31.0")),
            feed_poll_interval_sec=float(os.getenv("CTN_FEED_POLL_INTERVAL_SEC", "90.0")),
            news_poll_interval_sec=float(os.getenv("CTN_NEWS_POLL_INTERVAL_SEC", "300.0")),
            notifications_poll_interval_sec=float(os.getenv("CTN_NOTIF_POLL_INTERVAL_SEC", "30.0")),
            metrics_poll_interval_sec=float(os.getenv("CTN_METRICS_POLL_INTERVAL_SEC", "180.0")),
            auto_publish_approved=env_bool("CTN_AUTO_PUBLISH_APPROVED", True),
            auto_generate_drafts=env_bool("CTN_AUTO_GENERATE_DRAFTS", True),
            auto_approve_generated=env_bool("CTN_AUTO_APPROVE_GENERATED", True),
            auto_reply_notifications=env_bool("CTN_AUTO_REPLY_NOTIFICATIONS", True),
            auto_engage_likes=env_bool("CTN_AUTO_ENGAGE_LIKES", True),
            stealth_private_accounts=env_bool("CTN_STEALTH_PRIVATE_ACCOUNTS", False),
        )


def count_mentions(text: str) -> int:
    """Count @username mentions in post body."""
    return len(re.findall(r"(?<!\w)@[A-Za-z0-9_.]{1,32}", text))


def trigrams(text: str) -> set:
    """Word/character shingle set for near-duplicate detection."""
    cleaned = re.sub(r"https?://\S+", "", text.lower())
    cleaned = re.sub(r"[^a-z0-9#@\s]", " ", cleaned)
    tokens = cleaned.split()
    if len(tokens) < 3:
        return set(tokens)
    return {" ".join(tokens[i : i + 3]) for i in range(len(tokens) - 2)}


def jaccard_similarity(text_a: str, text_b: str) -> float:
    """Compute trigram Jaccard similarity between two texts."""
    set_a = trigrams(text_a)
    set_b = trigrams(text_b)
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def validate_post_content(
    text: str,
    *,
    is_reply: bool = False,
    recent_team_texts: Optional[List[str]] = None,
    max_similarity: float = 0.35,
) -> List[str]:
    """Validate text against competition rules, mention limits, backfire traps, and anti-bot similarity checks.
    Returns a list of error strings (empty list means valid).
    """
    errors: List[str] = []
    stripped = (text or "").strip()
    if not stripped:
        errors.append("Post body is empty.")
        return errors

    if len(stripped) > MAX_POST_CHARS:
        errors.append(f"Exceeds character limit: {len(stripped)}/{MAX_POST_CHARS} characters.")

    lower = stripped.lower()
    for phrase in FORBIDDEN_PHRASES:
        if phrase in lower:
            errors.append(f"Contains forbidden / prompt-injection wording: '{phrase}'.")

    for backfire in BACKFIRE_FORBIDDEN_PHRASES:
        if backfire in lower:
            errors.append(f"Contains NPC backfire trigger phrase: '{backfire}'.")

    mentions = count_mentions(stripped)
    max_mentions = MAX_REPLY_MENTIONS if is_reply else MAX_POST_MENTIONS
    if mentions > max_mentions:
        kind = "reply" if is_reply else "post"
        errors.append(f"Too many @mentions for a {kind}: {mentions}/{max_mentions}.")

    if recent_team_texts:
        for prev in recent_team_texts:
            if not prev:
                continue
            if prev.strip().lower() == stripped.lower():
                errors.append("Exact duplicate of a previous team post.")
                break
            sim = jaccard_similarity(stripped, prev)
            if sim >= max_similarity:
                errors.append(
                    f"Too similar to a recent team post (similarity={sim:.2f} >= {max_similarity:.2f}). "
                    "Vary phrasing to avoid inauthentic coordination flags."
                )
                break

    return errors
