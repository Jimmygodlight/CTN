import json
import re
from collections import Counter
from pathlib import Path

import pandas as pd
import streamlit as st

# The dashboard only reads saved JSON. It won't use CTN API requests.
project = Path(__file__).resolve().parent
data_file = project / "data" / "trending.json"
history_folder = project / "data" / "history"

# Quite basic keyword groups for now. We can improve this later.
topic_words = {
    "Health / hospitals": ["hospital", "nurse", "doctor", "health", "medical", "sick", "capacity"],
    "Mandates / freedom": ["mandate", "requirement", "freedom", "rights", "control", "compulsory", "forced"],
    "Evidence / risk": ["evidence", "proof", "risk", "research", "data", "science"],
    "Safeguards": ["sunset", "exemption", "appeal", "review", "safeguard", "end date", "time-bound"],
    "Privacy": ["privacy", "passport", "identity", "biometric", "surveillance", "digital id"],
    "Economy / jobs": ["economy", "business", "tourism", "jobs", "work", "employment"],
}


def get_topics(text):
    text = str(text).lower()
    found = []
    for name, words in topic_words.items():
        for word in words:
            # Match whole words so e.g. 'work' doesn't match 'network'
            if re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text):
                found.append(name)
                break
    return found if found else ["Other"]


def open_snapshot(path):
    with open(path, encoding="utf-8") as f:
        content = json.load(f)
    if isinstance(content, list):
        return content, "Unknown"
    if not isinstance(content, dict) or not isinstance(content.get("posts"), list):
        raise ValueError("JSON doesn't contain a list of posts")
    return content["posts"], content.get("timestamp", content.get("collected_at", "Unknown"))


st.set_page_config(page_title="CTN Post Dashboard", layout="wide")
st.title("CTN 2026 - Narrative Dashboard")
st.caption("Made with locally saved CTN posts. Opening this page makes no API requests.")

if not data_file.exists():
    st.error("No posts saved yet. Run main.py first.")
    st.stop()

try:
    posts, saved_at = open_snapshot(data_file)
except (OSError, ValueError, json.JSONDecodeError) as e:
    st.error(f"Couldn't load trending.json: {e}")
    st.stop()

if not posts:
    st.warning("The saved file is empty.")
    st.stop()

# Put the posts in a table
rows = []
for i, post in enumerate(posts):
    if not isinstance(post, dict):
        continue
    body = str(post.get("body") or "")
    links = re.findall(r"https?://[^\s]+", body)
    rows.append({
        "Rank": i + 1,
        "Post ID": str(post.get("post_id", "")),
        "Author": str(post.get("author_id", "")),
        "Text": body,
        "Topics": ", ".join(get_topics(body)),
        "Link": links[0] if links else ""
    })

if not rows:
    st.warning("No valid post objects in the saved file.")
    st.stop()

df = pd.DataFrame(rows)
counts = Counter()
for row in rows:
    counts.update(get_topics(row["Text"]))

st.write("Last saved:", saved_at)
a, b, c = st.columns(3)
a.metric("Posts", len(df))
b.metric("Authors", df["Author"].nunique())
c.metric("Topic groups", len(counts))

intel_path = project / "data" / "live_intel.json"
if intel_path.exists():
    try:
        intel = json.loads(intel_path.read_text(encoding="utf-8"))
        sb = intel.get("scoreboard", {})
        t10 = sb.get("trending_top10", {})
        hot = sb.get("trending_hot_share_pct", {})
        hvol = sb.get("hashtag_24h_volume", {})
        cit = sb.get("latest_citizen_pulse", {})
        st.subheader(f"Live Battlefield Scoreboard ({intel.get('updated_at_sydney', '')})")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Trending Top 10 (NO vs YES)", f"{t10.get('NO', 0)} vs {t10.get('YES', 0)}")
        c2.metric("Trending Hot Share (NO)", f"{hot.get('NO', 0)}%", f"YES: {hot.get('YES', 0)}%")
        c3.metric("24h Hashtag Share (NO)", f"{hvol.get('NO_share_pct', 0)}%", f"{hvol.get('NO', 0)} vs {hvol.get('YES', 0)}")
        c4.metric("Latest Real NPCs (NO/YES/?)", f"{cit.get('NO', 0)} / {cit.get('YES', 0)} / {cit.get('NEUTRAL', 0)}")
        if intel.get("actionable_reply_targets"):
            with st.expander("Top Actionable Citizen Reply Targets (Depth <= 6)", expanded=True):
                st.dataframe(pd.DataFrame(intel["actionable_reply_targets"]), hide_index=True)
    except Exception:
        pass

st.subheader("What people are discussing")
chart_data = pd.DataFrame([{"Topic": k, "Posts": v} for k, v in counts.most_common()])

# Keep a simple summary visible even if Streamlit's charts have issues.
for topic, amount in counts.most_common():
    st.write(f"**{topic}:** {amount} posts")
    st.progress(min(amount / len(df), 1.0))

# The chart is optional until we've confirmed it works on this computer.
if st.checkbox("Show topic bar chart"):
    st.bar_chart(chart_data.set_index("Topic"))

st.subheader("Browse posts")
search = st.text_input("Find a word, author or post ID")
choose_topics = st.multiselect("Filter topics", sorted(counts))

shown = df.copy()
if search.strip():
    # Simple substring search, not anything fancy
    value = search.strip()
    check = (
        shown["Text"].str.contains(value, case=False, regex=False)
        | shown["Post ID"].str.contains(value, case=False, regex=False)
        | shown["Author"].str.contains(value, case=False, regex=False)
    )
    shown = shown[check]

if choose_topics:
    shown = shown[shown["Text"].apply(lambda text: any(t in get_topics(text) for t in choose_topics))]

st.write(f"Showing {len(shown)} out of {len(df)} posts")
st.dataframe(shown, hide_index=True)
st.download_button("Download CSV", shown.to_csv(index=False), "ctn_posts.csv", "text/csv")

# This part is a bit separate from the table above but easier to update for now.
st.subheader("Topic history")
history = []
if history_folder.exists():
    for file in sorted(history_folder.glob("*.json")):
        try:
            older_posts, collected = open_snapshot(file)
            date = pd.to_datetime(collected, utc=True, errors="coerce")
            if pd.isna(date):
                continue
            topic_counts = Counter()
            for post in older_posts:
                if isinstance(post, dict):
                    topic_counts.update(get_topics(post.get("body", "")))
            history.append({"Date": date, **topic_counts})
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue

if len(history) < 2:
    st.info("Take a couple of snapshots with main.py at different times to see the chart.")
else:
    history_df = pd.DataFrame(history).fillna(0).sort_values("Date")
    history_df = history_df.set_index("Date")
    st.write("Here is what was collected in each snapshot:")
    st.dataframe(history_df)
    if st.checkbox("Show history line chart"):
        st.line_chart(history_df)
    st.caption("This is topic frequency in the sampled trending feed, not referendum votes or persuasion scores.")

with st.expander("A few things to keep in mind"):
    st.write("Keywords aren't perfect. One post might show up under multiple topics.")
    st.write("Trending posts aren't a representative sample of all citizens.")
    st.write("These charts don't tell us our official competition score.")

st.divider()
st.subheader("Constant-Run Daemon, Queue & Intelligence (Local Files)")
tab_daemon, tab_queue, tab_news, tab_blue = st.tabs(
    ["Rate Limits & Accounts", "Posting Queue & Counters", "Kingstonia News", "Blue-Track Candidates"]
)

with tab_daemon:
    status_path = project / "data" / "daemon_status.json"
    if status_path.exists():
        try:
            d_stat = json.loads(status_path.read_text(encoding="utf-8"))
            st.write(
                f"**Daemon State:** `{d_stat.get('state')}` | "
                f"**Updated:** `{d_stat.get('updated_at')}` | "
                f"**Last Event:** {d_stat.get('last_event')}"
            )
            if d_stat.get("popular_tags"):
                st.write("**Popular Tags (24h):**", ", ".join(f"`#{t}`" for t in d_stat["popular_tags"]))
            if d_stat.get("rate_buckets"):
                st.markdown("#### Team-Wide Rate Limit Buckets")
                st.dataframe(pd.DataFrame(d_stat["rate_buckets"]), hide_index=True)
            if d_stat.get("account_actions"):
                st.markdown("#### Account Action Counts (Stay < 100 to prevent auto-suspension)")
                st.dataframe(pd.DataFrame(d_stat["account_actions"]), hide_index=True)
        except Exception as e:
            st.warning(f"Could not read daemon_status.json: {e}")
    else:
        st.info("Run `python daemon.py` to populate live rate-limit and account telemetry.")

with tab_queue:
    q_path = project / "data" / "posting_queue.json"
    if q_path.exists():
        try:
            q_data = json.loads(q_path.read_text(encoding="utf-8"))
            q_items = q_data.get("items", [])
            if q_items:
                st.dataframe(pd.DataFrame(q_items), hide_index=True)
            else:
                st.info("Posting queue is currently empty.")
        except Exception as e:
            st.warning(f"Could not read posting_queue.json: {e}")
    else:
        st.info("No posting_queue.json yet.")

with tab_news:
    n_path = project / "data" / "latest_news.json"
    if n_path.exists():
        try:
            n_data = json.loads(n_path.read_text(encoding="utf-8"))
            articles = n_data.get("articles", [])
            if articles:
                news_rows = [
                    {
                        "Site": (a.get("site") or {}).get("name", ""),
                        "Published": a.get("published_at", ""),
                        "Title": a.get("title", ""),
                        "Summary": a.get("summary", ""),
                        "URL": a.get("url", ""),
                    }
                    for a in articles
                ]
                st.dataframe(pd.DataFrame(news_rows), hide_index=True)
            else:
                st.info("No news articles cached yet.")
        except Exception as e:
            st.warning(f"Could not read latest_news.json: {e}")
    else:
        st.info("Run `python daemon.py --once` to cache latest Kingstonia news articles.")

with tab_blue:
    b_path = project / "data" / "blue_candidates.jsonl"
    if b_path.exists():
        try:
            b_rows = [
                json.loads(line)
                for line in b_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            if b_rows:
                st.dataframe(pd.DataFrame(b_rows), hide_index=True)
            else:
                st.info("No duplicate/inauthentic opposing posts flagged yet.")
        except Exception as e:
            st.warning(f"Could not read blue_candidates.jsonl: {e}")
    else:
        st.info("No Blue-Track candidates flagged yet.")
