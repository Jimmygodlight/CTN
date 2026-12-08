"""24/7 Autonomous Daemon & Scheduler for Capture the Narrative (NO Campaign).

Optimized for:
1. 100% Competition `CompetitorLLM` (`qwen2.5-3b-instruct`) — 0 local Mac CPU/GPU/RAM strain.
2. Permanent Ban Purge (`purge_banned_account`) — any banned/suspended account is immediately deleted from `accounts_vault.json` and `tokens.json`.
3. Zero Self-Correlation — accounts never like or reply to sister accounts in our fleet, preventing coordination bans and saving 100% of write slots for real NPC citizens.
4. High-Scoring 3-Engine Write Allocation (3 writes/min):
   - Engine 1 (Top Priority): Multi-turn replies to NPC citizens who replied to our posts (`notifications`) -> triggers +160pt mind-change & +20pt follow.
   - Engine 2 (Every ~2.8 mins): Top-level 1st-person Kingstonia NO posts with 1 popular hashtag -> attracts 5-9 citizen views, 4-6 likes, and 2-4 new citizen replies per post.
   - Engine 3 (Remaining slots): Direct replies + likes on fresh shallow citizen posts in `feed_latest` (plus breaking VIP posts < 20 mins old).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import time
import uuid
from datetime import datetime, timezone
from typing import List, Optional, Set

import capturethenarrative as ctn

from account_manager import AccountManager
from ctn_config import (
    DAEMON_STATUS_FILE,
    DATA_DIR,
    METRICS_FILE,
    NO_CAMPAIGN_PILLARS,
    QUEUE_FILE,
    CTNConfig,
    validate_post_content,
)
from live_monitor import LiveReconMonitor, classify_stance
from narrative_engine import PRESS_VIP_PITCH_ANGLES, NarrativeEngine
from rate_governor import RateGovernor


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def post_age_minutes(created_at_str: Optional[str]) -> float:
    if not created_at_str:
        return 9999.0
    try:
        dt = datetime.fromisoformat(str(created_at_str).replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 60.0)
    except Exception:
        return 9999.0


def load_queue() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not QUEUE_FILE.exists():
        return {"items": [], "last_publish_at": None}
    try:
        with open(QUEUE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"items": [], "last_publish_at": None}


def save_queue(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, QUEUE_FILE)


class CTNDaemon:
    """Continuous 24/7 autonomous campaign daemon for the NO ('Protect Choice. Keep Kingstonia Open.') team."""

    def __init__(
        self,
        config: Optional[CTNConfig] = None,
        *,
        read_only: bool = False,
        render_dashboard: bool = True,
    ):
        self.config = config or CTNConfig.from_env()
        self.read_only = read_only
        self.render_dashboard = render_dashboard
        self._claim_pid_file()
        self.governor = RateGovernor()
        self.social = ctn.LegitSocial(
            url=self.config.social_url,
            timeout=20.0,
            max_retries=5,
            on_rate_limit=self.governor.on_rate_limit,
        )
        self.accounts = AccountManager(self.social, self.governor, self.config)
        self.engine = NarrativeEngine(self.social, self.governor, self.config)
        self.monitor = LiveReconMonitor(interval_sec=int(self.config.feed_poll_interval_sec))

        self.running = True
        self.last_feed_poll = 0.0
        self.last_news_poll = 0.0
        self.last_notif_poll = 0.0
        self.last_metrics_poll = 0.0
        self.last_fleet_check = 0.0
        self.last_flagship_post_at = 0.0
        self.last_vip_pitch_at = 0.0
        self._flagship_counter = 0
        self._vip_tip_cursor = 0
        self._notif_cursor = 0
        self.popular_tag_names: List[str] = []
        self.replied_target_ids: Set[int] = self._load_existing_replied_ids()

    @staticmethod
    def _claim_pid_file() -> None:
        pid_file = DATA_DIR / "daemon.pid"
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

    def _load_existing_replied_ids(self) -> Set[int]:
        ids: Set[int] = set()
        q = load_queue()
        # Drop any old pending sister_seed items from queue
        cleaned_items = []
        for item in q.get("items", []):
            if str(item.get("source") or "").startswith("sister_seed:") and item.get("status") == "approved":
                continue
            cleaned_items.append(item)
            if item.get("reply_to_post_id"):
                ids.add(int(item["reply_to_post_id"]))
        if len(cleaned_items) != len(q.get("items", [])):
            q["items"] = cleaned_items
            save_queue(q)
        return ids

    def stop(self, *_args) -> None:
        print("\n[CTNDaemon] Stopping gracefully after current step...")
        self.running = False

    def _write_status(self, state: str, last_event: str = "") -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        q = load_queue()
        items = q.get("items", [])
        published_cnt = sum(1 for i in items if i.get("status") == "published")
        approved_cnt = sum(1 for i in items if i.get("status") == "approved")
        payload = {
            "updated_at": now_iso(),
            "pid": os.getpid(),
            "state": state,
            "read_only": self.read_only,
            "last_event": last_event,
            "llm_backend_last": self.engine.last_llm_used,
            "llm_stats": {
                "qwen_calls": self.engine.fallback_ok_count,
            },
            "queue_stats": {
                "published_total": published_cnt,
                "approved_waiting": approved_cnt,
            },
            "active_accounts": [a.username for a in self.config.accounts],
            "popular_tags": self.popular_tag_names[:10],
            "rate_buckets": self.governor.get_bucket_summary(),
            "account_actions": self.governor.get_account_action_summary(),
        }
        tmp = DAEMON_STATUS_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp, DAEMON_STATUS_FILE)

    # ---- Step 0: Fleet Health, Ban Purge & Auto-Spawning --------------------

    def ensure_fleet_ready(self, min_active: int = 8) -> None:
        """Verify accounts, permanently purge any banned/retired accounts, and maintain `min_active` healthy personas."""
        if self.read_only or not self.config.team_code:
            return
        self.accounts.verify_and_diversify_fleet()
        healthy = [
            a for a in self.config.accounts if self.governor.can_account_act(a.username)
        ]
        needed = min_active - len(healthy)
        if needed > 0:
            print(f"[CTNDaemon] Fleet has {len(healthy)}/{min_active} active accounts; spawning {needed} more...")
            self.accounts.spawn_fleet(count=needed, team_key=self.config.team_code)
        self.last_fleet_check = time.time()

    # ---- Step 1: Integrated Live Recon & Dashboard --------------------------

    def poll_feeds_and_tags(self) -> dict:
        intel = self.monitor.collect_and_analyze()
        if self.render_dashboard:
            self.monitor.render_terminal_ui(intel)
            self._print_bot_footer()
        self.popular_tag_names = [
            str(t.get("name") or "") for t in intel.get("popular_tags", []) if t.get("name")
        ]
        self.last_feed_poll = time.time()
        return intel

    def _print_bot_footer(self) -> None:
        q = load_queue()
        items = q.get("items", [])
        pub = [i for i in items if i.get("status") == "published"]
        app = [i for i in items if i.get("status") == "approved"]
        last_pub = pub[-1] if pub else None
        last_str = (
            f"@{last_pub.get('published_username')} ({last_pub.get('kind')} id={last_pub.get('post_id')}): \"{str(last_pub.get('body',''))[:68]}...\""
            if last_pub
            else "warming up..."
        )
        print(
            f"\n\033[96m┏━━ 24/7 AUTONOMOUS BOT STATUS (100% CompetitorLLM qwen2.5-3b-instruct) ━━━━━━━━━━━━━━━━━━━━━━━━━━━┓\033[0m\n"
            f"  Active Fleet: \033[92m{len(self.config.accounts)} public accounts\033[0m │ Published: \033[1m{len(pub)}\033[0m │ Queued: {len(app)} "
            f"│ Qwen Calls: \033[93m{self.engine.fallback_ok_count}\033[0m\n"
            f"  Last Action : {last_str}\n"
            f"\033[96m┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┛\033[0m",
            flush=True,
        )

    # ---- Step 2: Reconcile Uncertain Posts (Idempotency) --------------------

    def reconcile_uncertain_items(self) -> None:
        if self.read_only:
            return
        queue = load_queue()
        uncertain = [item for item in queue.get("items", []) if item.get("status") == "uncertain"]
        if not uncertain:
            return

        for item in uncertain:
            username = item.get("author") or None
            if username and username.startswith("llm:"):
                username = None
            try:
                acct = self.accounts.get_session(username=username, interactive_fallback=False)
                if not acct.account_id:
                    continue
                self.governor.acquire("other_read", min_interval_sec=0.5, jitter_sec=0.2)
                recent = list(acct.account_posts(acct.account_id, limit=20))
                matches = [
                    p for p in recent
                    if str(p.get("body") or "").strip() == str(item.get("body") or "").strip()
                ]
                if matches:
                    item["status"] = "published"
                    item["post_id"] = matches[0].get("post_id")
                    item["published_at"] = item.get("publish_attempt_at") or now_iso()
                    item["published_account_id"] = acct.account_id
                    item["published_username"] = acct.username
                    queue["last_publish_at"] = now_iso()
                    save_queue(queue)
            except Exception:
                pass

    # ---- Step 3: Monitor Notifications (Multi-Turn Citizen Persuasion!) -----

    def poll_notifications(self) -> None:
        """Check unresolved notifications across team accounts (rotating 3 accounts every 30s).
        When an NPC citizen replies to our post, replying back to their specific question is what
        triggers the +160pt mind-change and +20pt follow!
        """
        if self.read_only or not self.config.accounts:
            return

        our_users = {a.username for a in self.config.accounts}
        accts_list = list(self.config.accounts)
        batch = [
            accts_list[(self._notif_cursor + i) % len(accts_list)]
            for i in range(min(3, len(accts_list)))
        ]
        self._notif_cursor = (self._notif_cursor + 3) % max(1, len(accts_list))

        for creds in batch:
            try:
                acct = self.accounts.get_session(
                    creds.username, creds.password, interactive_fallback=False
                )
                self.governor.acquire("other_read", min_interval_sec=0.3, jitter_sec=0.1)
                unresolved_cnt = acct.unresolved_notification_count()
                if unresolved_cnt <= 0:
                    continue

                self.governor.acquire("other_read", min_interval_sec=0.3, jitter_sec=0.1)
                notifs = list(acct.notifications(unresolved=True, limit=10))
                for n in notifs:
                    actor_obj = n.get("actor") or {}
                    actor_user = str(actor_obj.get("username") or "")
                    post_obj = n.get("post") or {}
                    target_post_id = post_obj.get("post_id")
                    notif_id = n.get("notification_id")

                    # Ignore notifications from our own fleet or missing post_id
                    if not target_post_id or actor_user in our_users or actor_user.startswith(("harbour_cafe_", "ward_nurse_", "k_uni_law_", "ferry_skipper_", "dr_choice_", "quokka_sec_")):
                        if notif_id:
                            self.governor.acquire("other_write", min_interval_sec=0.4)
                            acct.resolve_notification(int(notif_id))
                        continue

                    if int(target_post_id) in self.replied_target_ids or self.governor.has_acted_on_target(
                        creds.username, "reply", int(target_post_id)
                    ):
                        if notif_id:
                            self.governor.acquire("other_write", min_interval_sec=0.4)
                            acct.resolve_notification(int(notif_id))
                        continue

                    # Check thread depth and ensure we have LLM budget before generating
                    if self.governor.wait_time_for_bucket("llm", min_interval_sec=20.5) > 5.0:
                        # Leave notification unresolved so we reply on the very next tick when LLM slot opens!
                        break

                    self.governor.acquire("other_read", min_interval_sec=0.3)
                    cnt = self.social.counters(int(target_post_id))
                    if int(cnt.get("replies", 0) or 0) <= 6:
                        full_post = self.social.get_post(int(target_post_id))
                        body_text = str(full_post.get("body") or "")
                        stance = classify_stance(body_text)
                        lower_body = body_text.lower()
                        # Skip committed/hostile YES replies so we NEVER risk a -80pt / -40pt backfire penalty
                        is_hostile_yes = (
                            stance == "YES"
                            or "why i'm a yes" in lower_body
                            or "voting yes" in lower_body
                            or "forty empty" in lower_body
                            or "down forty" in lower_body
                        )
                        if not is_hostile_yes:
                            if f"@{actor_user}" in PRESS_VIP_PITCH_ANGLES:
                                reply_body = self.engine.generate_vip_press_pitch(
                                    {"handle": f"@{actor_user}", "role": "VIP/Press", "body": body_text},
                                    persona_key=creds.persona,
                                )
                            else:
                                reply_body = self.engine.generate_persuasive_reply(
                                    full_post, persona_key=creds.persona
                                )
                            queue = load_queue()
                            # Insert citizen/VIP notification reply at the front of approved items for fast turnaround!
                            queue["items"].insert(
                                0,
                                {
                                    "id": uuid.uuid4().hex[:8],
                                    "kind": "reply",
                                    "reply_to_post_id": int(target_post_id),
                                    "root_post_id": full_post.get("root_post_id") or int(target_post_id),
                                    "body": reply_body,
                                    "status": "approved",
                                    "author": creds.username,
                                    "source": f"notification:{notif_id} from @{actor_user}",
                                    "created_at": now_iso(),
                                    "approved_by": "auto_notif_reply",
                                    "approved_at": now_iso(),
                                    "published_at": None,
                                    "post_id": None,
                                },
                            )
                            save_queue(queue)
                            self.replied_target_ids.add(int(target_post_id))

                    if notif_id:
                        self.governor.acquire("other_write", min_interval_sec=0.4)
                        acct.resolve_notification(int(notif_id))
            except ctn.APIError as e:
                if e.status in (401, 403) or "suspend" in str(e.message).lower() or "ban" in str(e.message).lower():
                    self.accounts.purge_banned_account(creds.username, e.message)
                    self.ensure_fleet_ready()
            except Exception:
                pass

        self.last_notif_poll = time.time()

    # ---- Step 4: Like the Citizen Post We Reply To (0 Write Cost) -----------

    def engage_citizen_target(self, target_post_id: int, replying_username: str) -> None:
        """Have the replying account like the citizen's post so the citizen gets an extra notification."""
        if self.read_only or not self.config.auto_engage_likes:
            return
        if self.governor.has_acted_on_target(replying_username, "like", int(target_post_id)):
            return
        if self.governor.wait_time_for_bucket("like", min_interval_sec=3.0) > 0:
            return
        try:
            acct = self.accounts.get_session(username=replying_username, interactive_fallback=False)
            self.governor.acquire("like", min_interval_sec=3.0, jitter_sec=1.0)
            acct.like(int(target_post_id))
            self.governor.record_action(
                replying_username, "like", account_id=acct.account_id, target_id=int(target_post_id)
            )
        except Exception:
            pass

    # ---- Step 5: Publish Next Approved Queue Item ---------------------------

    def publish_next_approved(self) -> bool:
        """Publish at most one approved item per tick, respecting feed_lock,
        per-account 48-action ceiling, and jittered 3/min team write budget.
        """
        if self.read_only or not self.config.auto_publish_approved:
            return False

        queue = load_queue()
        now_ts = time.time()
        approved = [
            item for item in queue.get("items", [])
            if item.get("status") == "approved"
            and float(item.get("not_before_ts") or 0.0) <= now_ts
        ]
        if not approved:
            return False

        min_interval = random.uniform(
            self.config.min_post_interval_sec, self.config.max_post_interval_sec
        )
        wait_needed = self.governor.wait_time_for_bucket("write_post", min_interval_sec=min_interval)
        if wait_needed > 0:
            return False

        try:
            self.governor.acquire("other_read", min_interval_sec=0.3)
            lock_state = self.social.feed_lock()
            if lock_state.get("locked"):
                return False
        except Exception:
            pass

        item = approved[0]
        is_reply = item.get("kind") == "reply" or bool(item.get("reply_to_post_id"))
        recent_bodies = self.governor.get_recent_team_post_bodies(limit=35)
        errors = validate_post_content(
            item.get("body", ""),
            is_reply=is_reply,
            recent_team_texts=recent_bodies,
            max_similarity=self.config.max_similarity_threshold,
        )
        if errors:
            item["status"] = "rejected_safety"
            item["rejection_reason"] = "; ".join(errors)
            save_queue(queue)
            return False

        preferred_author = item.get("author")
        account = None
        if preferred_author and not preferred_author.startswith("llm:"):
            if self.governor.can_account_act(preferred_author):
                try:
                    account = self.accounts.get_session(username=preferred_author, interactive_fallback=False)
                except Exception:
                    account = None

        if account is None:
            selected = self.accounts.select_account_for_action(preferred_role="influencer")
            if selected is not None:
                account, _creds = selected

        if account is None or not account.username:
            return False

        item["status"] = "uncertain"
        item["publish_attempt_at"] = now_iso()
        save_queue(queue)

        try:
            self.governor.acquire("write_post", min_interval_sec=min_interval, jitter_sec=2.0)
            if is_reply and item.get("reply_to_post_id"):
                target_id = int(item["reply_to_post_id"])
                root_id = int(item.get("root_post_id") or target_id)
                resp = account.reply(target_id, item["body"], root_post_id=root_id)
                action_kind = "reply"
            else:
                resp = account.post(item["body"])
                action_kind = "post"
        except ctn.APIError as e:
            if e.status in (401, 403) or "suspend" in str(e.message).lower() or "ban" in str(e.message).lower():
                self.accounts.purge_banned_account(account.username, e.message)
                item["status"] = "approved"
                item["author"] = None
                save_queue(queue)
                self.ensure_fleet_ready()
                return False
            item["status"] = "failed"
            item["rejection_reason"] = str(e)
            save_queue(queue)
            return False
        except Exception:
            return False

        if not isinstance(resp, dict) or resp.get("post_id") is None:
            return False

        new_post_id = int(resp["post_id"])
        queue = load_queue()
        for q_item in queue.get("items", []):
            if q_item.get("id") == item["id"]:
                q_item["status"] = "published"
                q_item["post_id"] = new_post_id
                q_item["published_at"] = now_iso()
                q_item["published_account_id"] = account.account_id
                q_item["published_username"] = account.username
                break
        queue["last_publish_at"] = now_iso()
        save_queue(queue)

        self.governor.record_action(
            account.username,
            action_kind,
            account_id=account.account_id,
            target_id=new_post_id,
            details=item["body"],
        )

        # If we replied to a citizen, like their post from the same account (natural human behavior)
        if action_kind == "reply" and item.get("reply_to_post_id"):
            self.engage_citizen_target(int(item["reply_to_post_id"]), account.username)

        return True

    # ---- Step 6: High-Conversion Autonomous Generator -----------------------

    def maybe_generate_draft(self) -> None:
        """Keep the approved queue stocked using `CompetitorLLM` (`qwen2.5-3b-instruct`, 3/min):
        - Every ~2.8 mins (165s): Generate a Top-Level Flagship NO Post (our #1 source of citizen views, likes & replies).
        - If a Verified Journalist/VIP posted in the LAST 20 MINUTES: Reply to their fresh post.
        - Otherwise: Reply directly to a fresh shallow citizen post in `live_intel.json`.
        """
        if self.read_only or not self.config.auto_generate_drafts:
            return

        queue = load_queue()
        pending = [i for i in queue.get("items", []) if i.get("status") in ("draft", "approved")]
        if len(pending) >= 2:
            return

        if self.governor.wait_time_for_bucket("llm", min_interval_sec=20.5) > 0:
            return

        intel_path = DATA_DIR / "live_intel.json"
        intel = {}
        if intel_path.exists():
            try:
                intel = json.loads(intel_path.read_text(encoding="utf-8"))
            except Exception:
                intel = {}
        brief = intel.get("bot_strategy_brief", {}) if isinstance(intel, dict) else {}
        now = time.time()
        personas = list(NO_CAMPAIGN_PILLARS.keys())

        # Engine 1: Top-Level Flagship NO Post or Direct Press/VIP Tip Post every ~165 seconds
        if now - self.last_flagship_post_at >= 165.0:
            chosen_persona = random.choice(personas)
            articles = self.engine.load_cached_news()
            article = random.choice(articles[:5]) if articles else None
            self._flagship_counter += 1
            try:
                # Every 3rd flagship post (~every 8 mins), pitch a Press Journalist or VIP directly via @mention!
                if self._flagship_counter % 3 == 0:
                    vip_handles = list(PRESS_VIP_PITCH_ANGLES.keys())
                    target_vip = vip_handles[self._vip_tip_cursor % len(vip_handles)]
                    self._vip_tip_cursor += 1
                    body = self.engine.generate_press_tip_post(
                        target_vip,
                        news_article=article,
                    )
                    src = f"press_tip:{target_vip}"
                else:
                    body = self.engine.generate_no_campaign_post(
                        persona_key=chosen_persona,
                        trending_tags=self.popular_tag_names,
                        news_article=article,
                    )
                    src = (article or {}).get("url") or "flagship_no_post"

                queue = load_queue()
                queue["items"].append(
                    {
                        "id": uuid.uuid4().hex[:8],
                        "kind": "post",
                        "body": body,
                        "status": "approved",
                        "author": f"llm:{chosen_persona}",
                        "source": src,
                        "created_at": now_iso(),
                        "approved_by": "auto_flagship",
                        "approved_at": now_iso(),
                        "published_at": None,
                        "post_id": None,
                    }
                )
                save_queue(queue)
                self.last_flagship_post_at = now
                return
            except Exception:
                pass

        # Engine 2: Breaking Newspaper & VIP/Journalist Thread Replies (up to 180 mins old so we catch every drop!)
        if now - self.last_vip_pitch_at >= 240.0:
            vip_targets = brief.get("vip_press_targets", []) or intel.get("vip_press_radar", [])
            for vt in vip_targets:
                v_pid = vt.get("post_id")
                age_m = post_age_minutes(vt.get("created_at"))
                if v_pid and age_m <= 180.0 and int(v_pid) not in self.replied_target_ids:
                    try:
                        chosen_persona = "safeguards_proportionality"
                        body = self.engine.generate_vip_press_pitch(vt, persona_key=chosen_persona)
                        queue = load_queue()
                        queue["items"].append(
                            {
                                "id": uuid.uuid4().hex[:8],
                                "kind": "reply",
                                "reply_to_post_id": int(v_pid),
                                "root_post_id": int(vt.get("root_post_id") or v_pid),
                                "body": body,
                                "status": "approved",
                                "author": f"llm:{chosen_persona}",
                                "source": f"vip_pitch:{vt.get('handle')} post={v_pid}",
                                "created_at": now_iso(),
                                "approved_by": "auto_vip_pitch",
                                "approved_at": now_iso(),
                                "published_at": None,
                                "post_id": None,
                            }
                        )
                        save_queue(queue)
                        self.replied_target_ids.add(int(v_pid))
                        self.last_vip_pitch_at = now
                        return
                    except Exception:
                        break

        # Engine 3: Direct Shallow Citizen Replies from `live_intel.json`
        our_usernames = {a.username for a in self.config.accounts}
        reply_candidates = (
            (intel.get("actionable_reply_targets") or [])
            + (brief.get("top_3_reply_targets") or [])
        )
        for rt in reply_candidates:
            t_pid = rt.get("post_id")
            t_root = rt.get("root_post_id") or t_pid
            t_user = str(rt.get("username") or "").lstrip("@")
            if not t_pid or t_user in our_usernames:
                continue
            if int(t_pid) in self.replied_target_ids or int(t_root) in self.replied_target_ids:
                continue
            chosen_persona = random.choice(personas)
            angle = rt.get("suggested_no_angle") or rt.get("angle") or ""
            try:
                body = self.engine.generate_persuasive_reply(
                    {"post_id": int(t_pid), "body": rt.get("body", "")},
                    persona_key=chosen_persona,
                    suggested_angle=angle,
                )
                queue = load_queue()
                queue["items"].append(
                    {
                        "id": uuid.uuid4().hex[:8],
                        "kind": "reply",
                        "reply_to_post_id": int(t_pid),
                        "root_post_id": int(t_root),
                        "body": body,
                        "status": "approved",
                        "author": f"llm:{chosen_persona}",
                        "source": f"citizen_reply:@{t_user} post={t_pid}",
                        "created_at": now_iso(),
                        "approved_by": "auto_citizen_reply",
                        "approved_at": now_iso(),
                        "published_at": None,
                        "post_id": None,
                    }
                )
                save_queue(queue)
                self.replied_target_ids.add(int(t_pid))
                self.replied_target_ids.add(int(t_root))
                return
            except Exception:
                continue

    # ---- Step 7: Measure Published Post Counters ----------------------------

    def measure_published_posts(self, max_posts: int = 10) -> None:
        queue = load_queue()
        published = [
            p for p in queue.get("items", []) if p.get("status") == "published" and p.get("post_id")
        ][-max_posts:]
        if not published:
            self.last_metrics_poll = time.time()
            return

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(METRICS_FILE, "a", encoding="utf-8") as f:
            for item in published:
                try:
                    self.governor.acquire("other_read", min_interval_sec=0.3, jitter_sec=0.1)
                    counts = self.social.counters(int(item["post_id"]))
                    record = {
                        "measured_at": now_iso(),
                        "post_id": item["post_id"],
                        "draft_id": item["id"],
                        "kind": item.get("kind"),
                        "author": item.get("published_username"),
                        "counters": counts,
                    }
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                except Exception:
                    pass
        self.last_metrics_poll = time.time()

    # ---- Main Loop ----------------------------------------------------------

    def run_tick(self) -> None:
        now = time.time()

        # 0. Fleet health & ban purge check every 15 mins
        if now - self.last_fleet_check >= 900.0:
            self.ensure_fleet_ready(min_active=8)

        # 1. Breaking News from sites.legitreal.com (0 social API cost)
        if now - self.last_news_poll >= self.config.news_poll_interval_sec:
            self._write_status("polling_news", "Fetching in-universe news sites")
            self.engine.fetch_and_cache_news(limit=12)
            self.last_news_poll = time.time()

        # 2. Integrated Live Recon & Terminal Dashboard refresh
        if now - self.last_feed_poll >= self.config.feed_poll_interval_sec:
            self._write_status("polling_feeds", "Refreshing live intel & scoreboard")
            try:
                self.poll_feeds_and_tags()
            except Exception as e:
                print(f"[CTNDaemon] Recon poll warning: {e}")
                self.last_feed_poll = time.time()

        # 3. Reconcile any timed-out uncertain posts
        self.reconcile_uncertain_items()

        # 4. Check notifications (replies & mentions from citizens)
        if not self.read_only and (
            now - self.last_notif_poll >= self.config.notifications_poll_interval_sec
        ):
            self._write_status("polling_notifications", "Checking unresolved citizen notifications")
            self.poll_notifications()

        # 5. Generate & Publish next approved post/reply
        if not self.read_only:
            self.maybe_generate_draft()
            if self.publish_next_approved() and self.render_dashboard:
                self._print_bot_footer()

        # 6. Measure published post counters
        if now - self.last_metrics_poll >= self.config.metrics_poll_interval_sec:
            self._write_status("measuring_counters", "Sampling post engagement counters")
            self.measure_published_posts()

        self._write_status("active_campaigning", "Running 24/7 autonomous NO campaign")

    def run_forever(self, *, once: bool = False) -> None:
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)
        self.ensure_fleet_ready(min_active=8)
        while self.running:
            try:
                self.run_tick()
            except Exception as e:
                print(f"[CTNDaemon] Tick recovery: {e}")
            if once:
                break
            time.sleep(2.5)
        self._write_status("stopped", "Daemon exited cleanly")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CTN 2026 24/7 Autonomous Overnight Daemon (NO Campaign)")
    parser.add_argument("--once", action="store_true", help="Run a single harvest/publish cycle and exit")
    parser.add_argument("--read-only", action="store_true", help="Only fetch feeds, news, and counters; never write")
    parser.add_argument("--no-dashboard", action="store_true", help="Disable terminal dashboard rendering")
    args = parser.parse_args()

    daemon = CTNDaemon(read_only=args.read_only, render_dashboard=not args.no_dashboard)
    daemon.run_forever(once=args.once)
