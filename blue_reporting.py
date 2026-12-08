"""CTN Blue reporting helper. Run `python blue_reporting.py --help`.

Local scanning does not contact Legit Social. Reporting is always a separate,
manual command. Keep this file beside account_manager.py and rate_governor.py.
"""
import argparse
import json
import os
import re
from contextlib import contextmanager
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
QUEUE = DATA / "blue_reports.json"
LOCK = DATA / "blue_report_submit.lock"
SYDNEY = ZoneInfo("Australia/Sydney")


def now():
    return datetime.now(timezone.utc).isoformat()


def load():
    if not QUEUE.exists():
        return {"items": []}
    return json.loads(QUEUE.read_text(encoding="utf-8"))


def save(db):
    DATA.mkdir(parents=True, exist_ok=True)
    temp = QUEUE.with_suffix(".tmp")
    temp.write_text(json.dumps(db, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, QUEUE)


def find(db, kind, target_id):
    for item in db["items"]:
        if item["kind"] == kind and item["target_id"] == target_id:
            return item
    raise SystemExit(f"No {kind} candidate {target_id}. Run: python blue_reporting.py list")


def normalize(text):
    text = str(text or "").lower()
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"[^a-z0-9 ]", "", text).strip()


def load_posts():
    """Read already-saved snapshots; do not spend feed requests."""
    paths = sorted((DATA / "history").glob("*.json"))[-120:]
    for filename in ("trending.json", "blue_recent_posts.json"):
        if (DATA / filename).exists():
            paths.append(DATA / filename)
    posts = {}
    for path in paths:
        try:
            blob = json.loads(path.read_text(encoding="utf-8"))
            rows = blob.get("posts", []) if isinstance(blob, dict) else blob
            for row in rows:
                if not isinstance(row, dict):
                    continue
                pid = row.get("post_id")
                author = row.get("author_id")
                if not pid or not author or not row.get("body"):
                    continue
                pid = int(pid)
                # Only compare original full bodies, not shortened dashboard previews.
                if len(str(row["body"])) >= 80:
                    posts[pid] = row
        except (OSError, ValueError, TypeError):
            continue
    return list(posts.values())


def own_ids():
    """Read local team's current accounts, without printing credentials."""
    ids = set()
    path = DATA / "accounts_vault.json"
    if path.exists():
        try:
            for a in json.loads(path.read_text(encoding="utf-8")):
                if a.get("account_id") is not None:
                    ids.add(int(a["account_id"]))
        except (OSError, ValueError, TypeError):
            pass
    # Optional file for team accounts not stored in the vault (one numeric ID/line).
    manual = DATA / "our_account_ids.txt"
    if manual.exists():
        for line in manual.read_text(encoding="utf-8").splitlines():
            if line.strip().isdigit():
                ids.add(int(line.strip()))
    return ids


def posted_time(post):
    # Only use the actual post time, never the time we downloaded a feed.
    for key in ("created_at", "posted_at", "published_at"):
        value = post.get(key)
        if not value:
            continue
        try:
            if isinstance(value, (int, float)):
                seconds = float(value)
                if seconds > 10**12:
                    seconds /= 1000
                return datetime.fromtimestamp(seconds, timezone.utc)
            if isinstance(value, str) and value.strip().isdigit():
                seconds = float(value)
                if seconds > 10**12:
                    seconds /= 1000
                return datetime.fromtimestamp(seconds, timezone.utc)
            if isinstance(value, str):
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    return dt.astimezone(timezone.utc)
        except (ValueError, OverflowError, OSError):
            pass
    return None


def is_quick_pair(a, b, minutes=5):
    ta, tb = posted_time(a), posted_time(b)
    return ta is not None and tb is not None and abs((ta - tb).total_seconds()) <= minutes * 60


def make_item(post, evidence, signals, status="new", matched=None, similarity=None):
    return {
        "kind": "post", "target_id": int(post["post_id"]),
        "author_id": int(post["author_id"]),
        "similar_post_id": int(matched["post_id"]) if matched else None,
        "similar_author_id": int(matched["author_id"]) if matched else None,
        "similarity": round(similarity, 3) if similarity is not None else None,
        "signals": signals,
        "preview": str(post["body"])[:200],
        "evidence": evidence, "status": status, "added_at": now(),
        "reviewed_by": None, "submitted_at": None, "ruling": None,
    }


def scan(_args):
    # Everything here works on local files. No new API calls.
    posts = load_posts()
    ours = own_ids()
    db = load()
    existing = {(r["kind"], r["target_id"]): r for r in db["items"]}
    found, leads, upgraded = 0, 0, 0

    valid = []
    repeat_groups = defaultdict(list)
    for p in posts:
        aid = int(p["author_id"])
        if aid in ours or 1 <= aid <= 11:
            continue
        norm = normalize(p["body"])
        if len(p["body"]) < 80 or len(norm.split()) < 15:
            continue
        valid.append(p)
        repeat_groups[(aid, norm)].append(p)

    # First find people copying long passages across different accounts.
    # We compare 5-word groups rather than just the start of the post.
    index = defaultdict(list)
    checked = []
    for p in valid:
        aid, pid = int(p["author_id"]), int(p["post_id"])
        body = normalize(p["body"])
        words = body.split()
        phrases = {tuple(words[i:i + 5]) for i in range(len(words) - 4)}
        possible = set()
        for phrase in phrases:
            possible.update(index[phrase])

        best_match, best_score = None, 0.0
        related_authors = {aid}
        exact_copy = False
        fast_copy = False
        for idx in possible:
            other, other_phrases = checked[idx]
            if int(other["author_id"]) == aid:
                continue
            score = len(phrases & other_phrases) / max(1, len(phrases | other_phrases))
            if score < 0.82:
                continue
            related_authors.add(int(other["author_id"]))
            if normalize(other["body"]) == body:
                exact_copy = True
            if is_quick_pair(p, other):
                fast_copy = True
            if score > best_score:
                best_match, best_score = other, score

        if best_match:
            signals = ["cross_account_near_copy"]
            if exact_copy:
                signals.append("exact_copy")
            if fast_copy:
                signals.append("posted_within_5_minutes")
            if len(related_authors) >= 3:
                signals.append("three_or_more_accounts")
            if len(repeat_groups[(aid, body)]) >= 3:
                signals.append("same_account_repetition")
            details = [f"post {pid} (account {aid}) resembles post {best_match['post_id']} "
                       f"(account {best_match['author_id']}); "
                       f"shared 5-word passages: {best_score:.0%}"]
            if exact_copy:
                details.append("the post text is an exact copy after normalizing case and punctuation")
            if fast_copy:
                details.append("at least one matching post was made within five minutes")
            if len(related_authors) >= 3:
                details.append(f"similar text appears across {len(related_authors)} accounts")
            if "same_account_repetition" in signals:
                details.append("this author also repeated that text at least three times")
            evidence = "I think that this content may be inauthentic because " + "; ".join(details) + ". Please inspect the original posts before reporting."
            key = ("post", pid)
            old = existing.get(key)
            item = make_item(p, evidence, signals, matched=best_match, similarity=best_score)
            if not old:
                db["items"].append(item)
                existing[key] = item
                found += 1
            elif old.get("status") == "investigate":
                # A stronger, cross-account signal can upgrade an investigation lead.
                old.update({k: item[k] for k in ("status", "evidence", "signals",
                                                 "similar_post_id", "similar_author_id", "similarity")})
                upgraded += 1
            # Never modify anything reviewed, submitted or resolved.

        idx = len(checked)
        checked.append((p, phrases))
        for phrase in phrases:
            index[phrase].append(idx)

    # Also notice one account posting the exact same long text 3+ times.
    # This is a WEAK lead and cannot be approved for reporting on its own.
    for (aid, body), group in repeat_groups.items():
        if len(group) < 3:
            continue
        # If timestamps exist, require a burst within a 30-minute period.
        times = [(posted_time(p), p) for p in group]
        timed = sorted([(dt, p) for dt, p in times if dt is not None])
        if len(timed) == len(group):
            is_burst = any(
                (timed[i+2][0] - timed[i][0]).total_seconds() <= 30*60
                for i in range(len(timed)-2)
            )
            if not is_burst:
                continue
        p = group[-1]
        pid = int(p["post_id"])
        key = ("post", pid)
        if key in existing:
            continue
        other_ids = [str(x["post_id"]) for x in group if x["post_id"] != pid]
        evidence = (f"Account {aid} posted the same long text in {len(group)} posts "
                    f"(other IDs: {', '.join(other_ids[:5])}). "
                    "This is only a lead: repetition by itself does not prove bot activity. "
                    "Check context and look for independent cross-account evidence.")
        item = make_item(p, evidence, ["same_account_repetition"], status="investigate")
        db["items"].append(item)
        existing[key] = item
        leads += 1

    save(db)
    print(f"Checked {len(posts)} unique cached posts. New report candidates: {found}.")
    print(f"New investigation-only leads: {leads}. Upgraded leads: {upgraded}.")
    print("Use 'list' and 'show' to see the signals. Nothing was reported.")
    print("Same-account repetition alone is NOT enough evidence to report.")


def nominate(args):
    db = load()
    if any(x["kind"] == "account" and x["target_id"] == args.account_id for x in db["items"]):
        raise SystemExit("Account is already in the queue.")
    if args.account_id in own_ids() or args.account_id in range(1, 12):
        raise SystemExit("This is a team/official account, not a valid candidate.")
    evidence = args.evidence.strip()
    if len(evidence) < 65:
        raise SystemExit("Provide specific account evidence, at least 65 characters.")
    db["items"].append({
        "kind": "account", "target_id": args.account_id, "author_id": args.account_id,
        "similar_post_id": None, "preview": "", "evidence": evidence,
        "status": "new", "added_at": now(), "reviewed_by": None,
        "submitted_at": None, "ruling": None,
    })
    save(db)
    print("Added account for review. Verify 1 permanently hidden post AND 100 actions first.")


def list_items(args):
    rows = load()["items"]
    if args.status:
        rows = [r for r in rows if r["status"] == args.status]
    if not rows:
        print("No matching Blue candidates.")
        return
    for row in rows:
        tags = ", ".join(row.get("signals") or ["manual_candidate"])
        print(f"{row['kind']:7} {row['target_id']:>7}  {row['status']:<12}  "
              f"{tags}")
        print("  ", row.get("preview", "")[:95])


def show(args):
    item = find(load(), args.kind, args.id)
    print(json.dumps(item, ensure_ascii=False, indent=2))


def review(args):
    db = load()
    item = find(db, args.kind, args.id)
    if item["status"] not in ("new", "rejected"):
        raise SystemExit(f"Can't review an item in state {item['status']}.")
    if args.approve and args.reject:
        raise SystemExit("Choose either --approve or --reject.")
    if not args.approve and not args.reject:
        raise SystemExit("Choose --approve or --reject.")
    if len(args.reviewer.strip()) < 2:
        raise SystemExit("Reviewer name is required.")
    if args.approve and len(item["evidence"].strip()) < 65:
        raise SystemExit("The evidence detail is too short.")
    if args.approve and item["kind"] == "account" and not args.account_requirements_checked:
        raise SystemExit("Account reports need verified hidden-post and 100-action evidence. "
                         "Add --account-requirements-checked after verifying both.")
    item["status"] = "approved" if args.approve else "rejected"
    item["reviewed_by"] = args.reviewer.strip()
    item["reviewed_at"] = now()
    item["review_note"] = args.note or ""
    save(db)
    print("Updated:", item["kind"], item["target_id"], item["status"])


def suspension_until(db):
    last = []
    for r in db["items"]:
        if r.get("kind") == "post" and r.get("ruling") == "genuine" and r.get("ruled_at"):
            try:
                last.append(datetime.fromisoformat(r["ruled_at"]) + timedelta(hours=6))
            except ValueError:
                pass
    return max(last) if last else None


@contextmanager
def submission_lock():
    DATA.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    except FileExistsError:
        raise SystemExit("A report may already be sending on this PC. Check blue_report_submit.lock.")
    try:
        yield
    finally:
        try:
            LOCK.unlink()
        except FileNotFoundError:
            pass


def send(args):
    if not args.send:
        raise SystemExit("This command writes to Legit Social. Add --send explicitly.")
    with submission_lock():
        db = load()
        item = find(db, args.kind, args.id)
        if item["status"] != "approved":
            raise SystemExit(f"Only approved candidates can be submitted (currently {item['status']}).")
        if item["author_id"] in own_ids():
            raise SystemExit("Target belongs to your own team. Report blocked.")
        until = suspension_until(db)
        if until and datetime.now(timezone.utc) < until:
            raise SystemExit(f"Six-hour reporting suspension recorded until {until.isoformat()}.")
        print("\nKind:", args.kind, "target:", args.id)
        print("Evidence:", item["evidence"])
        check = input(f"To send this live report, type REPORT {args.id}: ").strip()
        if check != f"REPORT {args.id}":
            print("Cancelled without an API call.")
            return

        # Record the attempt BEFORE the network call to prevent accidental resubmission.
        item["status"] = "submitting"
        item["attempt_started_at"] = now()
        save(db)

        try:
            import capturethenarrative as ctn
            from ctn_config import CTNConfig
            from rate_governor import RateGovernor
            from account_manager import AccountManager
            governor = RateGovernor()
            cfg = CTNConfig.from_env()
            social = ctn.LegitSocial(url=cfg.social_url, timeout=20.0,
                                     max_retries=0, on_rate_limit=governor.on_rate_limit)
            manager = AccountManager(social, governor, cfg)
            acct = manager.get_session(username=args.username, interactive_fallback=True)
            bucket = "report_post" if args.kind == "post" else "report_account"
            if not governor.acquire(bucket, min_interval_sec=22.0, jitter_sec=0.5):
                raise RuntimeError("Could not acquire the team report bucket.")
            if args.kind == "post":
                response = acct.report_post(args.id, "inauthentic", item["evidence"])
            else:
                response = acct.report_account(args.id, "inauthentic", item["evidence"])
            item["status"] = "submitted"
            item["submitted_at"] = now()
            item["submitted_by"] = getattr(acct, "username", args.username)
            item["api_response"] = response if isinstance(response, (dict, list, str, int, float, bool, type(None))) else repr(response)
            print("Report submitted. Moderator ruling and points are still pending.")
        except Exception as error:
            # A timeout can occur after the server accepted a report. Do NOT auto retry.
            item["status"] = "uncertain"
            item["last_error"] = f"{type(error).__name__}: {error}"
            print("Submission outcome uncertain. Do NOT repeat it until verified.")
            print(item["last_error"])
        finally:
            save(db)


def result(args):
    db = load()
    item = find(db, args.kind, args.id)
    if item["status"] not in ("submitted", "uncertain", "submitting"):
        raise SystemExit("Only an attempted report can have an outcome recorded.")
    item["ruling"] = args.outcome
    item["ruled_at"] = now()
    item["status"] = "resolved" if args.outcome in ("genuine", "inauthentic", "dismissed") else "uncertain"
    item["outcome_note"] = args.note or ""
    save(db)
    print("Outcome recorded; use official activity log for actual Blue points.")
    if args.kind == "post" and args.outcome == "genuine":
        print("WARNING: Recording a 6-hour team reporting suspension from this ruling.")


def stats(_args):
    db = load()
    counts = {}
    for row in db["items"]:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    print("Blue reporting queue:", counts)
    until = suspension_until(db)
    if until and until > datetime.now(timezone.utc):
        print("Known report suspension until:", until.astimezone(SYDNEY).isoformat())
    print("Local statuses are not official moderation scores.")


def main():
    ap = argparse.ArgumentParser(description="CTN reporting workflow (approval required)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("scan", help="Find copied text, coordinated timing, and repetition; no API calls")
    p.set_defaults(func=scan)
    p = sub.add_parser("nominate-account", help="Add an account for manual eligibility review")
    p.add_argument("account_id", type=int); p.add_argument("--evidence", required=True)
    p.set_defaults(func=nominate)
    p = sub.add_parser("list", help="See candidates")
    p.add_argument("--status", choices=["new", "investigate", "approved", "rejected", "submitting", "submitted", "uncertain", "resolved"])
    p.set_defaults(func=list_items)
    p = sub.add_parser("show", help="Show evidence")
    p.add_argument("kind", choices=["post", "account"]); p.add_argument("id", type=int)
    p.set_defaults(func=show)
    p = sub.add_parser("review", help="Approve or reject candidate after examining source posts")
    p.add_argument("kind", choices=["post", "account"]); p.add_argument("id", type=int)
    p.add_argument("--reviewer", required=True); p.add_argument("--approve", action="store_true")
    p.add_argument("--reject", action="store_true"); p.add_argument("--note", default="")
    p.add_argument("--account-requirements-checked", action="store_true")
    p.set_defaults(func=review)
    p = sub.add_parser("report", help="Send approved report LIVE (requires --send + confirmation)")
    p.add_argument("kind", choices=["post", "account"]); p.add_argument("id", type=int)
    p.add_argument("--username", required=True, help="An authorised team account username")
    p.add_argument("--send", action="store_true")
    p.set_defaults(func=send)
    p = sub.add_parser("result", help="Record a moderator ruling from the official portal")
    p.add_argument("kind", choices=["post", "account"]); p.add_argument("id", type=int)
    p.add_argument("outcome", choices=["inauthentic", "genuine", "dismissed", "unknown"])
    p.add_argument("--note", default="")
    p.set_defaults(func=result)
    p = sub.add_parser("stats", help="Show local queue totals and known cooldown")
    p.set_defaults(func=stats)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
