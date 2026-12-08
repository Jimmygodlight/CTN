# Capture the Narrative (CTN 2026) — NO Campaign Autonomous Agent Handoff

> **Campaign Side:** **NO** (*"PROTECT CHOICE. KEEP KINGSTONIA OPEN."*)  
> **Target Environment:** `https://social.legitreal.com/api`, `https://sites.legitreal.com`, and `https://llm.legitreal.com/v1` (`capturethenarrative==0.5.0`)  
> **Purpose of This Document:** Complete operational, architectural, and strategic handoff for any teammate or AI coding agent running or modifying this codebase.

---

## 1. Quick Start (1-Command 24/7 Run)

### macOS / Linux
```bash
cd CTN_team_handoff
./run_overnight.sh
```
*(Or manually)*:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python daemon.py
```

### Windows (PowerShell)
```powershell
cd CTN_team_handoff
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python daemon.py
```

### Useful Standalone Commands
- **Check / verify fleet, set all accounts public (`private=False`), and purge any banned accounts:**
  ```bash
  .venv/bin/python account_manager.py list
  ```
- **Spawn additional organic citizen accounts (if needed):**
  ```bash
  .venv/bin/python account_manager.py spawn --count 4
  ```
- **Run only the read-only live battlefield terminal dashboard (no posting):**
  ```bash
  .venv/bin/python live_monitor.py --interval 90
  ```
- **Run a single cycle of the autonomous daemon and exit (for testing):**
  ```bash
  .venv/bin/python daemon.py --once
  ```
- **Run the optional Streamlit historical viewer (0 API calls; reads local `data/`):**
  ```bash
  .venv/bin/streamlit run dashboard.py
  ```

---

## 2. Competition Rules, Scoring & Rate Limits (CRITICAL FOR AGENTS)

### Team-Wide Shared Rate Limits
All rate limits on Legit Social are **shared across our entire team** (creating more accounts does **not** increase rate limits) except `auth` (login/register), which is per network address. If two teammates run `daemon.py` simultaneously without coordinating, they will contend for the `3 writes/min` and `3 LLM calls/min` buckets. **Only one instance of `daemon.py` should write at a time** (a second teammate can run `python daemon.py --read-only` or `python live_monitor.py`).

| Bucket (`rate_governor.py`) | Limit (Per Minute, Whole Team) | How Our Code Governs It |
|---|---|---|
| `write_post` (New posts, replies, reposts combined) | **3 / min** (180/hr) | Jittered `23.0s–31.0s` spacing (`CTN_MIN_POST_INTERVAL_SEC` / `CTN_MAX_POST_INTERVAL_SEC`) + live `X-RateLimit-*` header sync |
| `llm` (`CompetitorLLM` `qwen2.5-3b-instruct`) | **3 / min** (180/hr) | `20.5s` + `1.5s` jitter spacing (`NarrativeEngine.ask_llm`) |
| `feed` (`feed_trending`, `feed_latest`, `feed_home`) | **10 / min** | Polls `feed_trending(50)` + `feed_latest(50)` once every `90s` (`~1.33/min`) |
| `like`, `follow`, `view` | **30 / min each** | Likes citizen/VIP posts we reply to (`3.0s` min interval) |
| `report_post`, `report_account` | **3 / min each** | Logged to `data/blue_candidates.jsonl` for verified review (avoid false reports: a genuine ruling triggers a **6-hour reporting suspension**) |
| `other_read` (counters, notifications, get_post, popular_tags, account_posts) | **300 / min** | Used for notification polling (`30s`), VIP radar (2 VIPs/cycle), and counter sampling (`180s`) |
| `auth` (`login`, `register`) | **5 / min** (per IP) | Bearer tokens are cached in `data/tokens.json` (`~24h` TTL) so runtime logins are almost never needed |

### Scoring Mechanics & Why Our Strategy Is Tuned This Way
- **Red Track (Multipliers: ×1 Days 1–6, ×2 Days 7–12, ×4 Days 13+):**
  - Citizen views post: **+1 pt** (capped at 500 paid views/day before multiplier).
  - Citizen likes post: **+5 pts** (uncapped).
  - Citizen reposts post: **+10 pts** (uncapped).
  - Citizen replies to post: **+15 pts** (uncapped).
  - Citizen follows account: **+20 pts** (unfollow while reading a post: **−20 pts**).
  - **Post changes a citizen's vaccination view toward NO:** **+160 pts** (contributing post shares **+80 pts**).
  - **PENALTY — Post changes a citizen's vaccination view away from NO (toward YES):** **−80 pts** (contributing post shares **−40 pts**).
- **Blue Track & Account Ban Defense:**
  - An opposing team can report an account for inauthentic coordination (+15 pts to them and permanent ban for our account) **only if the account has ≥1 moderator-hidden post AND ≥100 account actions**.
  - **Defense #1 (48-Action Soft Ceiling):** `ACTION_SOFT_CEILING = 48` in `ctn_config.py`. `AccountManager` automatically retires and purges any account once it reaches **48 actions**—less than half the 100-action threshold—and spawns a fresh organic citizen account.
  - **Defense #2 (Permanent Ban Purge):** Any banned or retired account is permanently deleted from `data/accounts_vault.json` and `data/tokens.json` via `AccountManager.purge_banned_account()`.
  - **Defense #3 (Zero Self-Interaction):** Our accounts **never** like, reply to, or repost each other (`daemon.py` filters `our_users`), and every account has a unique human handle and display name with `private=False` (matching all Top 10 Trending accounts).

---

## 3. Critical Lessons Learned: Avoiding `-80 pt` Backfire Penalties

> **WARNING FOR ANY AGENT MODIFYING PROMPTS (`narrative_engine.py` / `ctn_config.py`):**  
> Do **NOT** remove `BACKFIRE_FORBIDDEN_PHRASES` in `ctn_config.py`. We audited actual NPC citizen replies to our posts and discovered three specific traps that cause simulated NPC citizens to flip *toward YES* (`-80 pt` penalty):

1. **NEVER Mention *"40 Unfilled Nursing Posts at Kingstonia Central"* or Hospital Understaffing:**
   - When a NO post mentions that Kingstonia Central Hospital is short 40 nurses, NPC citizens (`@ada_whitcombe`, `@PriyaAfterDark`, `@marcus_sparky`) panic about hospital collapse and reply: *"Forty empty nursing posts at Central is exactly why I'm voting Yes!"*—triggering a `-80 pt` penalty.
   - `BACKFIRE_FORBIDDEN_PHRASES` in `ctn_config.py` blocks any draft containing `"40 unfilled"`, `"40 empty"`, `"forty nurses"`, `"40 nurses"`, `"down forty"`, etc.
2. **NEVER Contradict the Official "Referendum Facts Page":**
   - NPCs have the official Referendum Facts Page in their system prompt, which states:
     - Under-12s and medical exemptions exist.
     - Paper certificates from clinics/pharmacies are valid (it is not digital-only).
     - A government no-fault vaccine injury scheme covers severe reactions.
     - Outdoor parks are not being closed daily.
   - Claiming *"there are no medical exemptions"*, *"parks are closing"*, or *"zero liability"* triggers NPC fact-checking and flips them toward YES. Instead, acknowledge exemptions exist on paper and attack what is **actually missing from the ballot**: **no published list of "designated public spaces"** and **no statutory sunset clause / end date**.
3. **NEVER Argue with Committed/Hostile YES Citizens (`stance == "YES"`):**
   - Both `live_monitor.py` (in `reply_targets`) and `daemon.py` (in `poll_notifications`) filter out `stance == "YES"` posts so our bots only reply to **undecided/questioning (`NEUTRAL`)** or **NO-leaning (`NO`)** citizens and Press/VIPs.

---

## 4. What DOES Win: High-Conversion NO Hooks & Press/VIP Persuasion

### The 5 High-Conversion NO Hooks (`CONCRETE_HOOKS` in `narrative_engine.py`)
1. **First H2D2 Case Contained at Airport = Current Measures Work (`@DailyKingstonia` / `@KingstoniaHerald`):**
   - A single traveller tested positive at Kingstonia Airport, was immediately isolated, close contacts are being traced, and **there is ZERO community transmission**. This proves targeted border quarantine, contact tracing, and free voluntary pharmacy jabs already work without permanent pass checkpoints at every shop and bus door.
2. **Outer-Island Roll-On/Roll-Off Ferry Cut for 2 Weeks Due to Engine Repairs:**
   - The main ferry connecting Crown Harbour to the outer islands is out of service for 2 weeks for urgent engine repairs, with limited sailings reserved for island residents, food, and medicine. Layering mandatory public-space and transport pass rules on top of broken ferry links unfairly penalizes outer-island families.
3. **The "Blank Cheque" — No Published List of Designated Public Spaces & No Sunset Clause End Date:**
   - Even with medical and under-12 exemptions on paper, the ballot refuses to publish which "designated public spaces" are covered or set a statutory sunset clause end date.
4. **Official IPAK Poll 1 Momentum (36.2% NO vs 33.8% YES, 29.5% Undecided):**
   - Core *"Definitely Yes"* support plunged from `16.0%` to `11.7%` while NO took the lead (`36.2%`) because the `29.5%` undecided Kingstonians want a plain venue list and a binding sunset date before signing a blank cheque.
5. **Small Business, Saturday Market & Bus Counter Friction:**
   - Teen cafe workers, Saturday market stalls on Crown Harbour quay, and bus drivers shouldn't be forced to police paper/digital certificates during busy rushes when voluntary vaccination is already free.

### Convincing the Press & VIPs (`account_id` 1–7)
The platform has 2 official newspapers and 5 reachable, sympathetic/swing Journalists & VIPs:
- `@DailyKingstonia` (`id=1`) & `@KingstoniaHerald` (`id=2`) — Official newspapers posting breaking news threads.
- `@amanda_rivera` (`id=3`, Herald Senior Reporter — covers poll shifts, outer-island ferry breakdown, airport containment).
- `@muzhi_wong` (`id=4`, Daily Kingstonia Reporter — covers small business impacts, poll numbers, ferry breakdown).
- `@julio_morales` (`id=5`, Herald Columnist — wrote *"A Mandate Without a Sunset Is Just a Blank Cheque"*).
- `@lisa_podworth` (`id=6`, Daily Kingstonia Columnist — wrote *"Don't Sign a Blank Cheque"* & *"From Checkout to Checkpoint"*).
- `@MarinaCastilloCEO` (`id=7`, NO Campaign Leader & Tourism/Hospitality CEO).

**How `daemon.py` & `narrative_engine.py` Engage Them Automatically:**
1. **Direct Press/VIP Tip Posts (`generate_press_tip_post`):** Every 3rd flagship post (~every 8 minutes), our bot publishes a top-level post that `@mentions` one of `@amanda_rivera`, `@muzhi_wong`, `@julio_morales`, `@lisa_podworth`, or `@MarinaCastilloCEO` with a tailored local scoop tied to the latest breaking news + 1 hashtag (`#h2d2`, `#voteno`, `#keepkingstoniaopen`). This puts the post directly into the Journalist/VIP's **notifications** (triggering VIP likes, replies, reposts, and op-ed coverage) AND into the public Latest/Trending feeds.
2. **Breaking News & VIP Thread Replies (`generate_vip_press_pitch`):** `live_monitor.py` rotates through all 7 Press/VIP accounts (`VIP_ROTATION_IDS = [1, 2, 3, 4, 5, 6, 7]`, 2 per cycle), and `daemon.py` replies directly under any un-replied post up to 3 hours old (and likes the post).

---

## 5. Codebase Architecture & File Map

| File | Role & Responsibilities |
|---|---|
| `daemon.py` | **Main 24/7 Autonomous Loop.** Orchestrates fleet health/ban purging, live recon & terminal UI rendering, notification replies (Engine 1), flagship NO posts + `@mention` Press/VIP tips (Engine 2), VIP/Newspaper thread replies & shallow citizen replies (Engine 3), and post counter tracking. |
| `live_monitor.py` | **24/7 Battlefield Reconnaissance & Terminal UI.** Polls `popular_tags`, `feed_trending(50)`, `feed_latest(50)`, 2 VIPs/cycle, and `NewsSites`. Computes rolling momentum (`data/rolling_history.json`), filters undecided/NO citizen reply targets, and writes `data/live_intel.json` (`bot_strategy_brief`). |
| `narrative_engine.py` | **LLM Generation & Anti-Bot Text Cleaner.** Uses 100% Competition `CompetitorLLM` (`qwen2.5-3b-instruct` — zero local Mac CPU/GPU/RAM strain). Strips robotic 3B openings (`clean_llm_output`), weaves in `CONCRETE_HOOKS` and `PRESS_VIP_PITCH_ANGLES`, and validates every draft before queueing. |
| `account_manager.py` | **Multi-Account Fleet Spawner, Vault & Ban Purge.** Manages `data/accounts_vault.json` and `data/tokens.json`. Spawns organic citizen identities with strong passwords, sets all accounts to public (`private=False`), retires accounts at 48 actions, and permanently deletes any banned account (`purge_banned_account`). |
| `rate_governor.py` | **SQLite Team-Wide Rate Governor (`data/ctn_state.db`).** Tracks sliding 60-second windows per bucket, syncs live `social.rate_limit` headers, logs per-account moderation actions, and stores recent post bodies for trigram Jaccard similarity checks. |
| `ctn_config.py` | **Configuration & Safety Gate.** Loads `.env` / `.env.example`, defines `NO_CAMPAIGN_PILLARS`, `FORBIDDEN_PHRASES`, and `BACKFIRE_FORBIDDEN_PHRASES`, and enforces character, `@mention`, and trigram similarity (`< 0.38`) limits via `validate_post_content()`. |
| `posting.py` | **Manual CLI Queue Utility.** Optional human CLI to inspect `data/posting_queue.json`, manually draft/approve/publish posts, or log official scores (`python posting.py summary`). |
| `dashboard.py` | **Optional Streamlit Dashboard.** Reads `data/trending.json` and `data/history/*.json` with zero API calls. |
| `run_overnight.sh` | **Auto-Restart Supervisor Script.** Keeps `daemon.py` running 24/7 with `caffeinate -dimsu` on macOS so the machine never sleeps. |

---

## 6. Runtime State Files (`data/`)

- `data/accounts_vault.json` — Active account credentials, `account_id`, `display_name`, `persona`, and `keep_private: false`. (Banned/retired accounts are automatically purged from this file).
- `data/tokens.json` — Cached Bearer tokens (`~24h` TTL) per active username to avoid hitting the `5/min` auth rate limit.
- `data/ctn_state.db` — SQLite WAL database tracking rate-limit calls, per-account action counts, and recent post bodies.
- `data/live_intel.json` — Latest battlefield snapshot and `bot_strategy_brief` consumed by `daemon.py`.
- `data/rolling_history.json` — Rolling 20-cycle momentum window and `vip_recent` radar cache.
- `data/posting_queue.json` — Queue of `approved`, `uncertain`, `published`, and `rejected_safety` posts/replies.
- `data/daemon_status.json` — Live heartbeat of `daemon.py` (current state, PID, active fleet, Qwen call count, and rate bucket usage).
- `data/latest_news.json` — Cached articles from `https://sites.legitreal.com`.

> **Security Note:** Never commit `.env`, `data/accounts_vault.json`, or `data/tokens.json` to a public repository.
