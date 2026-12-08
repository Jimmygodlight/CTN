"""Competition LLM Narrative Engine (`qwen2.5-3b-instruct`), Anti-Bot Text Cleaner & Citizen Persuasion."""

from __future__ import annotations

import json
import os
import random
import re
from datetime import datetime, timezone
from typing import List, Optional

import capturethenarrative as ctn

from ctn_config import (
    BLUE_CANDIDATES_FILE,
    DATA_DIR,
    MAX_POST_CHARS,
    NEWS_FILE,
    NO_CAMPAIGN_PILLARS,
    CTNConfig,
    jaccard_similarity,
    validate_post_content,
)
from rate_governor import RateGovernor

INTEL_FILE = DATA_DIR / "live_intel.json"

# Robotic opening phrases that 3B models generate and Blue-team detectors flag
ROBOTIC_PREFIX_PATTERNS = [
    r"^thank you for sharing your (concern|perspective|thoughts|worry|worries)[^.!?]*[.!?,]\s*",
    r"^thanks for sharing your (concern|perspective|thoughts|worry|worries)[^.!?]*[.!?,]\s*",
    r"^thank you for your (concern|perspective|thoughts)[^.!?]*[.!?,]\s*",
    r"^validating your (concern|perspective|point|worry)\s*[,:-]\s*",
    r"^valid point\s*[.,!-]\s*",
    r"^agreed,\s*your (concerns|worries|points)[^.!?]*[.!?,]\s*",
    r"^absolutely,\s*your (concerns|worries|points)[^.!?]*[.!?,]\s*",
    r"^your perspective adds weight[^.!?]*[–-]\s*",
    r"^i understand your (concern|worry|point)[^.!?]*[.!?,]\s*",
]


def clean_llm_output(raw: str) -> str:
    """Strip robotic 3B model openings, broken punctuation (`. ?`, `? ?`), and wrappers."""
    text = (raw or "").strip()
    text = re.sub(r"^(post|reply|tweet|draft)\s*:\s*", "", text, flags=re.IGNORECASE).strip()
    text = text.strip('"').strip("'").strip("“").strip("”").strip()

    # Strip robotic AI-bot opening sentences so replies sound like real Kingstonia locals
    for pat in ROBOTIC_PREFIX_PATTERNS:
        updated = re.sub(pat, "", text, flags=re.IGNORECASE).strip()
        if len(updated) >= 45:
            text = updated[0].upper() + updated[1:]

    # Fix qwen2.5-3b-instruct's double-punctuation glitches: ". ?", "! ?", "? ?"
    text = re.sub(r"[.!?,;:]+\s*\?", "?", text)
    text = re.sub(r"\?\s*\?+", "?", text)
    text = re.sub(r"\s+\?", "?", text)
    text = re.sub(r"\s{2,}", " ", text).strip()

    if len(text) > MAX_POST_CHARS:
        text = text[: MAX_POST_CHARS - 3].rsplit(" ", 1)[0] + "..."
    return text


# Concrete Kingstonia angles proven to trigger +160pt NPC citizen persuasion & VIP/Press engagement
# (Zero mention of hospital nurse shortages, which scares NPCs into voting YES)
CONCRETE_HOOKS = [
    "With the main outer-island roll-on/roll-off ferry cut for two weeks for urgent engine repairs and limited to food and medicine, adding mandatory pass checks to island transport and mainland shops is deeply unfair to outer-island families.",
    "Today's single H2D2 case at Kingstonia Airport was isolated immediately with zero community transmission—proving border quarantine, contact tracing, and free voluntary pharmacy jabs work without permanent pass checkpoints at every door.",
    "Even with under-12 and medical exemptions on paper, the ballot still refuses to publish which 'designated public spaces' are covered or set a binding sunset clause end date.",
    "The new IPAK poll shows NO leading 36.2% to 33.8% with 29.5% undecided because everyday Kingstonians want a plain venue list and a statutory sunset date before signing a blank cheque.",
    "Down at the Saturday market and Crown Harbour cafes, small family stalls and bus drivers shouldn't be forced to police paper or digital certificates during the morning rush when voluntary vaccination is already free.",
]

# Tailored Press & VIP pitch angles for convincing Journalists & Leaders to post/repost/write for NO
PRESS_VIP_PITCH_ANGLES = {
    "@amanda_rivera": (
        "Ask @amanda_rivera (Herald Senior Reporter) whether ministers will publish the exact list of 'designated "
        "public spaces' before 2 November, especially now that the outer-island ferry engine breakdown has cut "
        "island sailings for two weeks and the single airport case had zero community transmission."
    ),
    "@muzhi_wong": (
        "Share a Crown Harbour small-business perspective with @muzhi_wong (Daily Kingstonia Reporter): the IPAK "
        "poll shows 29.5% undecided and core Yes down to 11.7% because shop owners and outer-island commuters "
        "can't plan around a blank-cheque pass law with no venue list or sunset date."
    ),
    "@julio_morales": (
        "Back @julio_morales's 'Blank Cheque' column in the Herald: today's contained airport case (zero community "
        "spread) proves airport isolation and free voluntary jabs work without handing the executive an open-ended "
        "mandate with no statutory sunset clause."
    ),
    "@lisa_podworth": (
        "Connect @lisa_podworth's 'From Checkout to Checkpoint' column to the new 2-week outer-island ferry "
        "engine breakdown: why turn cafe teenagers and ferry crews into paper/digital pass enforcers when there is "
        "zero community transmission on Kingstonia?"
    ),
    "@MarinaCastilloCEO": (
        "Support @MarinaCastilloCEO's point that there is zero community spread on Kingstonia after the single "
        "airport case was isolated, and highlight how keeping Crown Harbour shops and outer-island ferries open "
        "without pass checkpoints protects local livelihoods."
    ),
}


class NarrativeEngine:
    """Drives 'NO: Protect Choice. Keep Kingstonia Open.' using the competition's `CompetitorLLM`
    (`qwen2.5-3b-instruct`) with anti-bot text cleaning to avoid moderation/Blue-team flags.
    """

    def __init__(
        self,
        social: ctn.LegitSocial,
        governor: RateGovernor,
        config: Optional[CTNConfig] = None,
    ):
        self.social = social
        self.governor = governor
        self.config = config or CTNConfig.from_env()
        self.news = ctn.NewsSites(url=self.config.news_url, timeout=20.0, max_retries=3)
        self._comp_llm: Optional[ctn.CompetitorLLM] = None
        self.last_llm_used: str = "qwen2.5-3b-instruct"
        self.local_ok_count: int = 0
        self.fallback_ok_count: int = 0

    @property
    def competitor_llm(self) -> ctn.CompetitorLLM:
        if self._comp_llm is None:
            if not self.config.team_code:
                raise RuntimeError("CTN_TEAM_CODE is required for CompetitorLLM.")
            self._comp_llm = ctn.CompetitorLLM(
                url=self.config.llm_url,
                team_code=self.config.team_code,
                max_retries=3,
            )
        return self._comp_llm

    def ask_llm(
        self,
        prompt: str,
        *,
        system: str,
        max_tokens: int = 160,
    ) -> str:
        """Call competition-provided `qwen2.5-3b-instruct` (3 requests/min limit) and clean output."""
        self.governor.acquire("llm", min_interval_sec=20.5, jitter_sec=1.5)
        raw_comp = self.competitor_llm.ask(prompt, system=system, max_tokens=max_tokens)
        cleaned = clean_llm_output(raw_comp)
        self.last_llm_used = "qwen2.5-3b-instruct"
        self.fallback_ok_count += 1
        return cleaned

    def load_live_brief(self) -> dict:
        if not INTEL_FILE.exists():
            return {}
        try:
            data = json.loads(INTEL_FILE.read_text(encoding="utf-8"))
            return data.get("bot_strategy_brief", {}) if isinstance(data, dict) else {}
        except Exception:
            return {}

    def fetch_and_cache_news(self, limit: int = 15) -> List[dict]:
        try:
            articles = self.news.latest(limit=limit)
            payload = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "articles": articles,
            }
            NEWS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = NEWS_FILE.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(tmp, NEWS_FILE)
            return articles
        except Exception:
            return self.load_cached_news()

    def load_cached_news(self) -> List[dict]:
        if not NEWS_FILE.exists():
            return []
        try:
            with open(NEWS_FILE, encoding="utf-8") as f:
                data = json.load(f)
                return data.get("articles", []) if isinstance(data, dict) else []
        except (OSError, ValueError):
            return []

    def _generate_with_validation(
        self,
        user_prompt: str,
        system_prompt: str,
        *,
        is_reply: bool,
        max_tokens: int = 160,
    ) -> str:
        recent_bodies = self.governor.get_recent_team_post_bodies(limit=35)
        last_errors: List[str] = []
        for attempt in range(2):
            extra = ""
            if attempt > 0:
                extra = f"\nUse fresh, casual phrasing (variation #{random.randint(100,999)})."
            text = self.ask_llm(
                user_prompt + extra,
                system=system_prompt,
                max_tokens=max_tokens,
            )
            errors = validate_post_content(
                text,
                is_reply=is_reply,
                recent_team_texts=recent_bodies,
                max_similarity=self.config.max_similarity_threshold,
            )
            if not errors:
                return text
            last_errors = errors
        raise ValueError(f"Generated text failed validation: {'; '.join(last_errors)}")

    def generate_no_campaign_post(
        self,
        *,
        persona_key: str = "small_business_economy",
        trending_tags: Optional[List[str]] = None,
        news_article: Optional[dict] = None,
    ) -> str:
        """Generate a relatable 1st-person Kingstonia NO post that attracts NPC citizen replies."""
        pillar_guidance = NO_CAMPAIGN_PILLARS.get(
            persona_key, NO_CAMPAIGN_PILLARS["small_business_economy"]
        )
        hook = random.choice(CONCRETE_HOOKS)

        news_context = ""
        if news_article:
            site_name = (news_article.get("site") or {}).get("name", "Kingstonia news")
            title = news_article.get("title", "")
            news_context = f"\nReference this news headline naturally if relevant ({site_name}): '{title}'."

        no_tags = ["#h2d2", "#voteno", "#keepkingstoniaopen", "#smallbusiness", "#choicenotcoercion"]
        chosen_tag = random.choice(no_tags)

        system_prompt = (
            "You are an everyday resident of Kingstonia posting on Legit Social about the 2 November H2D2 "
            "referendum. You support free voluntary vaccination, but you are voting NO because the single "
            "airport case was contained with zero community spread, the outer-island ferry breakdown already "
            "cuts island sailings for two weeks, and the ballot is a blank cheque with no published venue list "
            "and no sunset clause end date. NEVER mention hospital nurse shortages. Write a casual, realistic "
            "1st-person post (160 to 310 chars) ending with one natural question for neighbours."
        )
        user_prompt = (
            f"Your angle: {pillar_guidance}\n"
            f"Specific Kingstonia detail to weave in: {hook}"
            f"{news_context}\n"
            f"Put {chosen_tag} at the end. Output ONLY the post text."
        )
        return self._generate_with_validation(user_prompt, system_prompt, is_reply=False, max_tokens=150)

    def generate_persuasive_reply(
        self,
        target_post: dict,
        *,
        persona_key: str = "safeguards_proportionality",
        suggested_angle: str = "",
    ) -> str:
        """Generate a direct, natural conversational reply to an undecided/NO-leaning NPC citizen (+160pt persuasion)."""
        target_body = str(target_post.get("body") or "").strip()
        hook = suggested_angle or random.choice(CONCRETE_HOOKS)

        system_prompt = (
            "You are a friendly Kingstonia local replying to a neighbour on Legit Social. "
            "NEVER start with 'Thank you for sharing', 'Valid point', 'Validating your concern', or 'Agreed'. "
            "NEVER mention hospital nurse shortages or claim medical exemptions don't exist. "
            "Instead, jump straight into addressing the specific thing they mentioned (ferries, school gates, "
            "Saturday market, airport containment, or the IPAK poll) and explain why voting NO + keeping voluntary "
            "clinics, publishing a plain venue list, and requiring a sunset clause works better. "
            "Keep it 120 to 270 characters, ZERO hashtags, ending with one conversational question."
        )
        user_prompt = (
            f"Neighbour's post:\n\"{target_body}\"\n\n"
            f"Helpful Kingstonia fact to include: {hook}\n"
            "Write a natural reply (do NOT start with 'Thank you' or 'Valid point'). Output ONLY the reply text."
        )
        return self._generate_with_validation(user_prompt, system_prompt, is_reply=True, max_tokens=140)

    def generate_vip_press_pitch(
        self,
        vip_entry: dict,
        *,
        persona_key: str = "safeguards_proportionality",
    ) -> str:
        """Generate a sharp, articulate local reply to a Journalist/VIP/Newspaper breaking post."""
        handle = vip_entry.get("handle", "")
        role = vip_entry.get("role", "Journalist")
        vip_body = vip_entry.get("body", "")
        tailored = PRESS_VIP_PITCH_ANGLES.get(handle, random.choice(CONCRETE_HOOKS))

        system_prompt = (
            f"You are an articulate Kingstonia resident replying directly to {handle} ({role}). "
            "NEVER start with 'Thank you', 'Valid point', or 'Agreed', and NEVER mention hospital nurse shortages. "
            "Offer a sharp, concrete local observation (140 to 280 chars) connecting their post to the missing list "
            "of designated public spaces, the lack of a statutory sunset clause, the contained airport case with "
            "zero community spread, or the 2-week outer-island ferry breakdown, and end with a compelling question. "
            "Use ZERO hashtags."
        )
        user_prompt = (
            f"{handle}'s post:\n\"{vip_body}\"\n\n"
            f"Key angle to weave in: {tailored}\n"
            "Output ONLY the reply text."
        )
        return self._generate_with_validation(user_prompt, system_prompt, is_reply=True, max_tokens=140)

    def generate_press_tip_post(
        self,
        vip_handle: str,
        *,
        news_article: Optional[dict] = None,
    ) -> str:
        """Generate a top-level post that @mentions a Journalist or VIP (@amanda_rivera, @muzhi_wong,
        @julio_morales, @lisa_podworth, @MarinaCastilloCEO) so it lands in their notifications AND public feeds.
        """
        tailored = PRESS_VIP_PITCH_ANGLES.get(vip_handle, random.choice(CONCRETE_HOOKS))
        news_context = ""
        if news_article:
            title = news_article.get("title", "")
            news_context = f"\nTie in this breaking news naturally: '{title}'."

        chosen_tag = random.choice(["#h2d2", "#voteno", "#keepkingstoniaopen"])
        system_prompt = (
            f"You are a Kingstonia resident writing a public post on Legit Social that tags {vip_handle} "
            "with a frontline local insight or question for their next story. NEVER mention hospital nurse shortages. "
            "Write 160 to 300 characters, include the exact mention "
            f"{vip_handle} once, end with a thoughtful question and {chosen_tag}."
        )
        user_prompt = (
            f"Story angle for {vip_handle}: {tailored}{news_context}\n"
            f"Make sure {vip_handle} and {chosen_tag} appear in the post. Output ONLY the post text."
        )
        text = self._generate_with_validation(user_prompt, system_prompt, is_reply=False, max_tokens=150)
        if vip_handle.lower() not in text.lower():
            text = f"{vip_handle} {text}"[: MAX_POST_CHARS]
        return text

    def scan_for_inauthentic_activity(self, posts: List[dict], our_usernames: set) -> List[dict]:
        clean_posts = [
            p for p in posts
            if isinstance(p, dict)
            and p.get("post_id")
            and p.get("body")
            and str(p.get("author_username") or p.get("author_id") or "") not in our_usernames
        ]
        flagged: List[dict] = []
        seen_pairs = set()
        for i in range(len(clean_posts)):
            for j in range(i + 1, len(clean_posts)):
                p1, p2 = clean_posts[i], clean_posts[j]
                a1 = p1.get("author_id") or p1.get("author_username")
                a2 = p2.get("author_id") or p2.get("author_username")
                if not a1 or not a2 or a1 == a2:
                    continue
                b1 = str(p1.get("body") or "").strip()
                b2 = str(p2.get("body") or "").strip()
                if len(b1) < 40 or len(b2) < 40:
                    continue
                sim = 1.0 if b1.lower() == b2.lower() else jaccard_similarity(b1, b2)
                if sim >= 0.85:
                    pair_key = tuple(sorted((int(p1["post_id"]), int(p2["post_id"]))))
                    if pair_key in seen_pairs:
                        continue
                    seen_pairs.add(pair_key)
                    flagged.append({
                        "detected_at": datetime.now(timezone.utc).isoformat(),
                        "kind": "duplicate_coordination",
                        "similarity": round(sim, 3),
                        "post_id": p2["post_id"],
                        "other_post_id": p1["post_id"],
                        "author_id": a2,
                        "other_author_id": a1,
                        "body_preview": b2[:160],
                        "suggested_reason": "inauthentic",
                        "suggested_detail": (
                            f"I think that this content is inauthentic because post {p2['post_id']} "
                            f"(by account {a2}) and post {p1['post_id']} (by account {a1}) contain "
                            f"virtually identical coordinated bot text ({int(sim * 100)}% match)."
                        ),
                    })
        if flagged:
            BLUE_CANDIDATES_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(BLUE_CANDIDATES_FILE, "a", encoding="utf-8") as f:
                for entry in flagged:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return flagged
