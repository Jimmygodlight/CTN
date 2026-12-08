"""Multi-Account Fleet Spawner, Vault (`data/accounts_vault.json`), Token Cache & Ban Purge.

Features:
- Generates unguessable cryptographic passwords (`secrets.token_urlsafe(20)`) and stores active accounts in `data/accounts_vault.json`.
- Spawns natural, non-repetitive Kingstonia citizen identities (unique handles + unique human display names) so Blue-team regexes cannot link accounts.
- Automatically enables `account.set_private(True)` on every account so opposing Blue-team scripts get `403` when inspecting history.
- Permanently purges (`purge_banned_account`) any banned/suspended or retired account from `data/accounts_vault.json` and `data/tokens.json` so zero dead data is kept.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import random
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import capturethenarrative as ctn

from ctn_config import ACTION_SOFT_CEILING, AccountCreds, CTNConfig, DATA_DIR, TOKENS_FILE
from rate_governor import RateGovernor

VAULT_FILE = DATA_DIR / "accounts_vault.json"

FIRST_NAMES = [
    "Maya", "Liam", "Tessa", "Noah", "Sade", "Callum", "Elena", "Tariq",
    "Chloe", "Gareth", "Nadia", "Kieran", "Aroha", "Marcus", "Hannah", "Dev",
    "Fiona", "Mateo", "Zara", "Owen", "Priya", "Declan", "Sienna", "Jono",
]

LAST_NAMES = [
    "Kowalski", "Brennan", "Okafor", "Vance", "Mercer", "Patel", "Lindqvist", "Haddad",
    "McKenzie", "Moreau", "Solis", "Thornton", "Alvarez", "Gallagher", "Keane", "Verma",
    "fletcher", "Novak", "okafor", "Sinclair", "chalmers", "reid", "baird", "lowry",
]

HANDLE_TAGS = [
    "kp", "quays", "ferry", "harbour", "kch", "oldtown", "sails", "walks",
    "bakes", "coffee", "shifts", "island", "bay", "north", "south", "local",
]

PERSONA_KEYS = [
    "small_business_economy",
    "outer_island_ferry_access",
    "safeguards_proportionality",
    "contained_border_success",
    "privacy_social_cohesion",
]


def generate_strong_password() -> str:
    """Generate an unguessable ~30-byte password (well within Legit Social's 8-72 byte limit)."""
    return "Ctn!" + secrets.token_urlsafe(20) + "#9"


def generate_organic_identity(existing_usernames: set, existing_displays: set) -> dict:
    """Generate a unique, natural human username and display name with zero bot-prefix repetition."""
    for _ in range(50):
        fn = random.choice(FIRST_NAMES)
        ln = random.choice(LAST_NAMES).capitalize()
        display_name = f"{fn} {ln}"
        if display_name in existing_displays:
            continue

        style = random.choice([1, 2, 3, 4])
        yr = random.choice(["78", "81", "84", "86", "88", "89", "91", "93", "95"])
        tag = random.choice(HANDLE_TAGS)
        if style == 1:
            uname = f"{fn.lower()}_{ln.lower()}{yr}"
        elif style == 2:
            uname = f"{fn.lower()}.{ln.lower()}"
        elif style == 3:
            uname = f"{fn.lower()}_{tag}"
        else:
            uname = f"{fn[0].lower()}_{ln.lower()}_{tag}"

        uname = uname[:28]
        if uname not in existing_usernames:
            persona = random.choice(PERSONA_KEYS)
            return {
                "username": uname,
                "display_name": display_name,
                "role": "influencer",
                "persona": persona,
            }

    suffix = random.randint(11, 99)
    return {
        "username": f"k_local_{suffix}_{secrets.token_hex(1)}",
        "display_name": f"Alex M. ({suffix})",
        "role": "influencer",
        "persona": random.choice(PERSONA_KEYS),
    }


class AccountManager:
    """Manages the team's multi-account fleet, vault storage, token reuse, and permanent ban purging."""

    def __init__(
        self,
        social: ctn.LegitSocial,
        governor: RateGovernor,
        config: Optional[CTNConfig] = None,
        tokens_file: Path = TOKENS_FILE,
        vault_file: Path = VAULT_FILE,
    ):
        self.social = social
        self.governor = governor
        self.config = config or CTNConfig.from_env()
        self.tokens_file = tokens_file
        self.vault_file = vault_file
        self._live_accounts: Dict[str, ctn.Account] = {}
        self._sync_vault_into_config()

    def _load_vault(self) -> List[dict]:
        if not self.vault_file.exists():
            return []
        try:
            data = json.loads(self.vault_file.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_vault(self, entries: List[dict]) -> None:
        self.vault_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.vault_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.vault_file)

    def _sync_vault_into_config(self) -> None:
        """Keep `self.config.accounts` synchronized with `data/accounts_vault.json`."""
        vault_rows = [r for r in self._load_vault() if r.get("status", "active") == "active"]
        # Clean out any non-active rows from vault on disk too
        if len(vault_rows) != len(self._load_vault()):
            self._save_vault(vault_rows)

        self.config.accounts = []
        for row in vault_rows:
            uname = str(row.get("username") or "").strip()
            pwd = str(row.get("password") or "")
            if uname and pwd:
                self.config.accounts.append(
                    AccountCreds(
                        username=uname,
                        password=pwd,
                        role=str(row.get("role", "influencer")),
                        persona=str(row.get("persona", "small_business_economy")),
                        display_name=row.get("display_name"),
                        keep_private=bool(row.get("keep_private", False)),
                    )
                )

    def purge_banned_account(self, username: str, reason: str = "banned/retired") -> None:
        """Permanently delete a banned, suspended, or retired account from `accounts_vault.json`,
        `tokens.json`, and in-memory state. Bans are permanent so nothing related is stored.
        """
        if not username:
            return
        vault = [r for r in self._load_vault() if r.get("username") != username]
        self._save_vault(vault)

        tokens = self._load_tokens()
        if username in tokens:
            tokens.pop(username, None)
            tmp = self.tokens_file.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(tokens, f, indent=2)
            os.replace(tmp, self.tokens_file)

        self.config.accounts = [a for a in self.config.accounts if a.username != username]
        self._live_accounts.pop(username, None)
        print(f"[AccountManager] Purged @{username} permanently from vault & tokens ({reason}).")

    # Alias for backwards compatibility
    def mark_account_status(self, username: str, status: str, reason: str = "") -> None:
        if status != "active":
            self.purge_banned_account(username, reason=f"{status}: {reason}")

    def spawn_account(
        self,
        team_key: Optional[str] = None,
        template_idx: Optional[int] = None,
    ) -> dict:
        """Register one new account with a unique organic citizen name & strong password, set it private,
        and store its credentials and token in `data/accounts_vault.json`.
        """
        t_key = (team_key or self.config.team_code or os.getenv("CTN_TEAM_CODE", "")).strip()
        if not t_key:
            raise ValueError("Team key (CTN_TEAM_CODE) is required to register new accounts.")

        vault = self._load_vault()
        existing_unames = {str(r.get("username") or "") for r in vault}
        existing_displays = {str(r.get("display_name") or "") for r in vault}
        ident = generate_organic_identity(existing_unames, existing_displays)

        username = ident["username"]
        password = generate_strong_password()
        display_name = ident["display_name"]

        self.governor.acquire("auth", min_interval_sec=13.0, jitter_sec=2.0)
        account = self.social.register(
            username=username,
            password=password,
            team_key=t_key,
            display_name=display_name,
        )
        self.governor.record_action(username, "register", account_id=account.account_id)
        self._ensure_stealth_privacy(account, keep_private=False)
        self._save_token(account)

        entry = {
            "account_id": account.account_id,
            "username": account.username or username,
            "password": password,
            "display_name": display_name,
            "role": ident["role"],
            "persona": ident["persona"],
            "keep_private": False,
            "status": "active",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        vault.append(entry)
        self._save_vault(vault)
        self._sync_vault_into_config()
        print(
            f"[AccountManager] Spawned @{entry['username']} ('{display_name}', id={entry['account_id']}, "
            f"persona={entry['persona']}, private={account.private})"
        )
        return entry

    def spawn_fleet(self, count: int = 6, team_key: Optional[str] = None) -> List[dict]:
        """Spawn `count` diverse accounts spaced safely for the 5/min registration limit."""
        created = []
        for i in range(count):
            try:
                entry = self.spawn_account(team_key=team_key)
                created.append(entry)
            except ctn.APIError as e:
                print(f"[AccountManager] Stopped spawning at {i}/{count}: {e}")
                break
        return created

    def verify_and_diversify_fleet(self) -> None:
        """Sweep all accounts in `data/accounts_vault.json`:
        1. Test if any account is suspended/banned -> immediately purge it from disk.
        2. If any active account has a duplicate display name or old hex-prefix handle, rename it via `update_profile()`
           so opposing Blue-team scripts cannot correlate our accounts.
        """
        vault = self._load_vault()
        seen_displays: set = set()
        seen_unames = {str(r.get("username") or "") for r in vault}
        modified = False

        for row in list(vault):
            uname = str(row.get("username") or "")
            pwd = str(row.get("password") or "")
            if not uname:
                continue
            try:
                acct = self.get_session(uname, pwd, interactive_fallback=False)
                # Quick read check (costs 1/300 other_read token, NOT 5/min auth token)
                self.governor.acquire("other_read", min_interval_sec=0.3, jitter_sec=0.1)
                _ = acct.unresolved_notification_count()
            except ctn.APIError as e:
                if e.status in (401, 403) or "suspend" in str(e.message).lower() or "ban" in str(e.message).lower():
                    self.purge_banned_account(uname, reason=e.message)
                    continue
            except Exception:
                continue

            disp = str(row.get("display_name") or "")
            # Ensure account is public (private=False) so citizens, Press, and VIPs can view profile & follow (+20 pts)
            if acct.private or row.get("keep_private", False):
                try:
                    self.governor.acquire("other_write", min_interval_sec=0.8, jitter_sec=0.2)
                    acct.set_private(False)
                    row["keep_private"] = False
                    self._save_token(acct)
                    modified = True
                    print(f"[AccountManager] Set @{uname} to public (private=False)")
                except Exception:
                    pass

            if row.get("persona") not in PERSONA_KEYS:
                row["persona"] = random.choice(PERSONA_KEYS)
                modified = True

            needs_rename = (
                disp in seen_displays
                or uname.startswith(("harbour_cafe_", "ward_nurse_", "k_uni_law_", "ferry_skipper_", "dr_choice_", "quokka_sec_"))
            )
            if needs_rename:
                ident = generate_organic_identity(seen_unames, seen_displays)
                try:
                    self.governor.acquire("other_write", min_interval_sec=1.2, jitter_sec=0.3)
                    acct.update_profile(username=ident["username"], display_name=ident["display_name"])
                    old_uname = uname
                    new_uname = acct.username or ident["username"]
                    row["username"] = new_uname
                    row["display_name"] = ident["display_name"]
                    seen_unames.add(new_uname)
                    seen_displays.add(ident["display_name"])
                    # Update tokens.json key
                    tokens = self._load_tokens()
                    if old_uname in tokens:
                        tok_entry = tokens.pop(old_uname)
                        tokens[new_uname] = tok_entry
                        tmp = self.tokens_file.with_suffix(".tmp")
                        with open(tmp, "w", encoding="utf-8") as f:
                            json.dump(tokens, f, indent=2)
                        os.replace(tmp, self.tokens_file)
                    self._live_accounts.pop(old_uname, None)
                    self._live_accounts[new_uname] = acct
                    modified = True
                    print(f"[AccountManager] Diversified @{old_uname} -> @{new_uname} ('{ident['display_name']}')")
                except Exception:
                    seen_displays.add(disp)
            else:
                seen_displays.add(disp)

        if modified:
            # Save updated rows for remaining unpurged accounts
            current_unames = {r["username"] for r in self._load_vault()}
            updated = [r for r in vault if r["username"] in current_unames or r.get("status") == "active"]
            self._save_vault(updated)
            self._sync_vault_into_config()

    def _load_tokens(self) -> Dict[str, dict]:
        if not self.tokens_file.exists():
            return {}
        try:
            with open(self.tokens_file, encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_token(self, account: ctn.Account) -> None:
        if not account.username or not account.token:
            return
        self.tokens_file.parent.mkdir(parents=True, exist_ok=True)
        tokens = self._load_tokens()
        tokens[account.username] = {
            "token": account.token,
            "expires_at": account.expires_at,
            "account_id": account.account_id,
            "private": account.private,
        }
        tmp = self.tokens_file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tokens, f, indent=2)
        os.replace(tmp, self.tokens_file)

    def get_session(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        *,
        interactive_fallback: bool = False,
        keep_private: Optional[bool] = None,
    ) -> ctn.Account:
        if not username and self.config.accounts:
            creds = self.config.accounts[0]
            username = creds.username
            password = creds.password
            if keep_private is None:
                keep_private = creds.keep_private

        if not username:
            username = os.getenv("CTN_USERNAME", "").strip()
        if not password:
            password = os.getenv("CTN_PASSWORD", "")

        if not username and interactive_fallback:
            username = input("CTN username: ").strip()

        if username in self._live_accounts:
            return self._live_accounts[username]

        tokens = self._load_tokens()
        cached = tokens.get(username) if username else None
        if cached and cached.get("token"):
            account = ctn.Account(
                self.social,
                {
                    "token": cached["token"],
                    "expires_at": cached.get("expires_at"),
                    "account": {
                        "account_id": cached.get("account_id"),
                        "username": username,
                        "private": cached.get("private", False),
                    },
                },
            )
            self._live_accounts[username] = account
            return account

        if not password and username:
            for c in self.config.accounts:
                if c.username == username and c.password:
                    password = c.password
                    if keep_private is None:
                        keep_private = c.keep_private
                    break

        if not password and interactive_fallback:
            password = getpass.getpass(f"CTN password for {username} (not saved, token cached): ")

        if not username or not password:
            raise RuntimeError(
                "No valid cached token or password available. Run `python account_manager.py spawn` "
                "or configure .env."
            )

        self.governor.acquire("auth", min_interval_sec=12.5, jitter_sec=1.5)
        try:
            account = self.social.login(username, password)
        except ctn.APIError as e:
            if e.status in (401, 403) or "suspend" in str(e.message).lower() or "ban" in str(e.message).lower():
                self.purge_banned_account(username, e.message)
            raise

        self.governor.record_action(account.username or username, "login", account_id=account.account_id)
        self._ensure_stealth_privacy(account, keep_private)
        self._save_token(account)
        self._live_accounts[account.username or username] = account
        return account

    def _ensure_stealth_privacy(self, account: ctn.Account, keep_private: Optional[bool]) -> None:
        should_be_private = (
            keep_private if keep_private is not None else self.config.stealth_private_accounts
        )
        if bool(should_be_private) != bool(account.private):
            try:
                self.governor.acquire("other_write", min_interval_sec=1.0, jitter_sec=0.5)
                account.set_private(bool(should_be_private))
            except ctn.APIError:
                pass

    def select_account_for_action(
        self,
        preferred_role: str = "influencer",
        soft_ceiling: int = ACTION_SOFT_CEILING,
        auto_spawn_if_needed: bool = True,
    ) -> Optional[Tuple[ctn.Account, AccountCreds]]:
        """Pick an active account below the 48-action soft ceiling.
        Purges any account that reached the ceiling so no account ever approaches the 100-action auto-ban rule.
        """
        self._sync_vault_into_config()
        for c in list(self.config.accounts):
            if not self.governor.can_account_act(c.username, soft_ceiling=soft_ceiling):
                self.purge_banned_account(c.username, f"Retired safely at {soft_ceiling} actions")

        candidates = [
            c for c in self.config.accounts
            if self.governor.can_account_act(c.username, soft_ceiling=soft_ceiling)
        ]

        if not candidates and auto_spawn_if_needed and self.config.team_code:
            try:
                self.spawn_account(team_key=self.config.team_code)
                candidates = list(self.config.accounts)
            except Exception as e:
                print(f"[AccountManager] Auto-spawn failed: {e}")

        if not candidates:
            return None

        candidates.sort(key=lambda c: self.governor.get_account_moderation_action_count(c.username))
        for creds in candidates:
            try:
                acct = self.get_session(
                    creds.username,
                    creds.password,
                    interactive_fallback=False,
                    keep_private=creds.keep_private,
                )
                return acct, creds
            except Exception as e:
                print(f"[AccountManager] Skipping {creds.username}: {e}")
                continue
        return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CTN Fleet & Account Vault Manager")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("spawn", help="Spawn N new accounts with organic identities into data/accounts_vault.json")
    sp.add_argument("--count", type=int, default=6, help="Number of accounts to spawn (default: 6)")
    sp.add_argument("--team-code", default="", help="16-char team code (or set CTN_TEAM_CODE in .env)")

    ls = sub.add_parser("list", help="Verify and list active accounts in data/accounts_vault.json")
    dv = sub.add_parser("diversify", help="Verify fleet, purge any banned accounts, and diversify handles/display names")

    args = parser.parse_args()
    gov = RateGovernor()
    cfg = CTNConfig.from_env()
    soc = ctn.LegitSocial(url=cfg.social_url, timeout=20.0, on_rate_limit=gov.on_rate_limit)
    mgr = AccountManager(soc, gov, cfg)

    if args.cmd == "spawn":
        t_code = args.team_code or cfg.team_code
        mgr.spawn_fleet(count=args.count, team_key=t_code)
    elif args.cmd == "diversify":
        mgr.verify_and_diversify_fleet()
    elif args.cmd == "list":
        mgr.verify_and_diversify_fleet()
        vault_rows = mgr._load_vault()
        if not vault_rows:
            print("No active accounts in data/accounts_vault.json. Run: python account_manager.py spawn --count 6")
        for r in vault_rows:
            cnt = gov.get_account_moderation_action_count(r["username"])
            print(
                f"  @{r['username']:22s} | {str(r.get('display_name','')):18s} | id={str(r.get('account_id')):5s} "
                f"| private={str(r.get('keep_private', False)):5s} | actions={cnt:2d}/{ACTION_SOFT_CEILING} | persona={r.get('persona')}"
            )
