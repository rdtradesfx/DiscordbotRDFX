#!/usr/bin/env python3
"""
Weekly viral short-video finder -> Discord, plus fresh original hooks.

Sources: Instagram Reels and TikTok (Apify) and YouTube Shorts (free YouTube Data API).
Flow: scrape -> filter tiers (best first, then broader) -> follower lookup -> rank (outlier + shares)
      -> read covers (text, topic, niche fit) -> top N to Discord -> write original hooks -> remember.

See README.md for setup.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import sys
import time
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from hooks import (CoverReader, HookBook, generate_hooks, human, keyword_relevance, load_library, sniff_mime)
from sources import (PLATFORM_ICONS, PLATFORM_LABELS, fetch_youtube, normalize_instagram, normalize_tiktok)

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SENT_PATH = ROOT / "sent.json"
SENT_KEEP = 3000          # how many post IDs to remember
WEEKS_PER_MONTH = 4.35
TYPICAL_SEND_TO_LIKE = 0.14   # median sends/likes across Ryan's 17 example reels

# Best-first. A reel is taken from the first tier it qualifies for; later tiers only fill the gaps.
DEFAULT_TIERS = [
    {"min_views": 100000, "min_like_ratio": 0.03, "days_back": 30, "max_duration": 20},
    {"min_views": 50000, "min_like_ratio": 0.03, "days_back": 30, "max_duration": 30},
    {"min_views": 100000, "min_like_ratio": 0.02, "days_back": 60, "max_duration": 30},
    {"min_views": 25000, "min_like_ratio": 0.02, "days_back": 30, "max_duration": 45},
    {"min_views": 25000, "min_like_ratio": 0.02, "days_back": 90, "max_duration": 60},
    {"min_views": 10000, "min_like_ratio": 0.0, "days_back": 90, "max_duration": 90},
]

# Creators from Ryan's example screenshots. Their reels are always scraped.
SEED_ACCOUNTS = ["dmck_fit", "dariusbujo", "kadinofficialll", "pierceskubbs", "cloud__ventures",
                 "fletchafade", "j4ckclow", "gardnerburke", "dimitrytrades", "adanxai", "trssxtrades",
                 "tylerdustymindset", "koltonemond", "phystrades"]

DEFAULTS = {
    # Instagram
    "hashtags": [],
    "accounts": [],
    "seed_accounts": SEED_ACCOUNTS,
    "hashtag_posts": 6,
    "account_posts": 10,
    # TikTok (Apify)
    "tiktok": {
        "enabled": True,
        "hashtags": ["lockedin", "entrepreneurmindset", "millionairemindset", "sidehustle", "9to5", "tradermindset"],
        "accounts": [],
        "seed_accounts": ["marco.gierzinger"],
        "search_queries": ["locked in business motivation", "relatable entrepreneur life"],
        "posts_per_source": 10,
    },
    # YouTube Shorts (free Data API, needs YOUTUBE_API_KEY)
    "youtube": {
        "enabled": True,
        "queries": ["entrepreneur motivation", "locked in mindset money", "relatable 9 to 5 business owner",
                    "trading mindset"],
        "results_per_query": 25,
        "max_videos": 120,
        "max_duration": 60,
        "region": "",
    },
    "max_posts_total": 300,          # hard cap on Apify items per run (Instagram + TikTok together)
    "tiers": DEFAULT_TIERS,
    "niche": ("money, business, entrepreneurship, trading, motivation and discipline ('locked in'), and "
              "relatable humour for ambitious people: short punchy statements about success, haters, luck, "
              "friends, family and the 9-to-5"),
    "min_relevance": 6,              # 0-10 niche fit needed (Claude vision); keywords are used without a key
    "broll_only": False,             # True = skip talking heads / memes (needs the Claude key)
    "require_screen_text": True,     # skip reels whose cover has no overlaid text
    "rank_by": "blend",              # blend | outlier | shares
    "auto_creators": 12,             # creators whose reels were picked are scraped again next week
    "max_words": 30,
    "top_n": 10,
    "fresh_hooks": 10,               # original hooks written per run (needs ANTHROPIC_API_KEY); 0 = off
    "hook_max_words": 30,
    "history_keep": 600,
    "max_profile_lookups": 80,
    "max_ocr_images": 200,
    "vision_model": "claude-haiku-5-5",
    "hook_model": "claude-sonnet-5-5",
    "timezone": "Europe/London",
    "apify": {
        "hashtag_actor": "apify/instagram-hashtag-scraper",
        "reel_actor": "apify/instagram-reel-scraper",
        "profile_actor": "apify/instagram-profile-scraper",
        "tiktok_actor": "clockworks/tiktok-scraper",
        "monthly_credit_usd": 5.0,
        "est_usd_per_1000": {"hashtag": 2.3, "reel": 2.6, "profile": 2.6, "tiktok": 1.7},
        "run_timeout_secs": 900,
    },
}

LAYOUT_LABELS = {"broll_text": "b-roll + text", "talking_head": "talking head",
                 "screen_recording": "screen recording", "meme_image": "meme", "other": "other layout"}


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- config / state

def normalise_tiers(raw: list[dict], cfg: dict) -> list[dict]:
    tiers = []
    for t in raw:
        tiers.append({
            "min_views": int(t.get("min_views", 0)),
            "min_like_ratio": float(t.get("min_like_ratio", 0)),
            "days_back": int(t.get("days_back", 30)),
            "max_duration": float(t["max_duration"]) if t.get("max_duration") else None,
            "broll_only": bool(t.get("broll_only", cfg["broll_only"])),
        })
    return tiers


def load_config() -> dict:
    user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = {**DEFAULTS, **user}
    for key in ("apify", "tiktok", "youtube"):
        cfg[key] = {**DEFAULTS[key], **user.get(key, {})}
    cfg["apify"]["est_usd_per_1000"] = {
        **DEFAULTS["apify"]["est_usd_per_1000"],
        **user.get("apify", {}).get("est_usd_per_1000", {}),
    }
    cfg["tiers"] = normalise_tiers(user.get("tiers") or DEFAULT_TIERS, cfg)
    return cfg


def load_state() -> tuple[list[str], list[str], dict]:
    try:
        data = json.loads(SENT_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    if isinstance(data, list):
        data = {"sent": data}
    creators = data.get("creators", {})
    return ([str(x) for x in data.get("sent", [])], [str(x) for x in data.get("hooks", [])],
            {str(k): int(v) for k, v in creators.items()} if isinstance(creators, dict) else {})


def save_state(ids: list[str], hooks: list[str], creators: dict, keep_hooks: int) -> None:
    SENT_PATH.write_text(json.dumps({"sent": ids[-SENT_KEEP:], "hooks": hooks[-keep_hooks:],
                                     "creators": creators}, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8")


def clean_handle(s: str) -> str:
    return re.sub(r"\s+", "", str(s)).lstrip("#@").lower()


def dedupe(seq):
    seen, out = set(), []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def auto_creators(creators: dict, platform: str, exclude: set[str], k: int) -> list[str]:
    """Creators whose reels were picked in earlier weeks, most successful first."""
    ranked = sorted(((n, key.split(":", 1)[1]) for key, n in creators.items()
                     if key.startswith(platform + ":")), reverse=True)
    return [name for _, name in ranked if name not in exclude][:k]


# --------------------------------------------------------------------------- filter tiers

def short_num(n: float) -> str:
    return f"{n / 1_000_000:g}M" if n >= 1_000_000 else f"{n / 1_000:g}K" if n >= 1_000 else f"{int(n)}"


def tier_label(t: dict) -> str:
    dur = f" · ≤{t['max_duration']:.0f}s" if t.get("max_duration") else ""
    return f"{short_num(t['min_views'])}+ views · ≥{t['min_like_ratio'] * 100:.0f}% likes · {t['days_back']} days{dur}"


def envelope(tiers: list[dict]) -> dict:
    """The loosest limits across all tiers: anything outside it can never be selected."""
    durations = [t["max_duration"] for t in tiers]
    return {"min_views": min(t["min_views"] for t in tiers),
            "min_like_ratio": min(t["min_like_ratio"] for t in tiers),
            "days_back": max(t["days_back"] for t in tiers),
            "max_duration": None if any(d is None for d in durations) else max(durations)}


def tier_ok(p: dict, t: dict, now: datetime) -> bool:
    if not p["is_video"] or p["ts"] is None:
        return False
    if p["ts"] < now - timedelta(days=t["days_back"]) or p["views"] < t["min_views"]:
        return False
    if not p["likes_hidden"] and p["like_ratio"] < t["min_like_ratio"]:
        return False
    d = p["duration"]
    return not (t.get("max_duration") and d is not None and d > t["max_duration"])


def prefilter(posts: list[dict], tiers: list[dict], now: datetime, sent: set[str]) -> list[dict]:
    env = envelope(tiers)
    return [p for p in posts if p["id"] not in sent and tier_ok(p, env, now)]


def funnel(posts: list[dict], t: dict, now: datetime, sent: set[str]) -> str:
    """Shows where posts drop out, so an empty result is never a mystery."""
    stages = [("scraped", posts)]
    s = [p for p in posts if p["is_video"] and p["views"] > 0]
    stages.append(("videos with views", s))
    s = [p for p in s if p["id"] not in sent]
    stages.append(("not sent before", s))
    s = [p for p in s if p["ts"] and p["ts"] >= now - timedelta(days=t["days_back"])]
    stages.append((f"last {t['days_back']} days", s))
    s = [p for p in s if p["views"] >= t["min_views"]]
    stages.append((f"{human(t['min_views'])}+ views", s))
    s = [p for p in s if p["likes_hidden"] or p["like_ratio"] >= t["min_like_ratio"]]
    stages.append((f"≥{t['min_like_ratio'] * 100:.0f}% likes", s))
    if t.get("max_duration"):
        s = [p for p in s if p["duration"] is None or p["duration"] <= t["max_duration"]]
        stages.append((f"≤{t['max_duration']:.0f}s", s))
    return " → ".join(f"{len(items)} {name}" for name, items in stages)


# --------------------------------------------------------------------------- Apify

def run_get(run, camel: str, snake: str):
    """Read a field from an Apify run, whether the client returns a dict (old) or a model (new)."""
    if run is None:
        return None
    if isinstance(run, dict):
        return run.get(camel)
    return getattr(run, snake, None)


class Cost:
    """Tracks Apify spend. Uses Apify's reported usage when it is credible, else an estimate."""

    def __init__(self, est_rates: dict):
        self.total = 0.0
        self.est = est_rates
        self.estimated = False

    def add(self, label: str, run, n_items: int, kind: str) -> None:
        reported = run_get(run, "usageTotalUsd", "usage_total_usd")
        estimate = n_items / 1000 * self.est[kind]
        # Pay-per-result actors can report 0 platform usage, so never go below the estimate.
        if reported is None or float(reported) < estimate:
            actual, tag = estimate, "estimated"
            self.estimated = True
        else:
            actual, tag = float(reported), "reported by Apify"
        self.total += actual
        log(f"Apify cost [{label}]: ${actual:.4f} ({tag}, {n_items} items)")


def apify_run(client, actor_id: str, run_input: dict, label: str, timeout: int,
              max_items: int | None = None):
    """Run an actor and return (run, items). Retries once on failure.
    Works across apify-client versions (the timeout argument was renamed twice)."""

    def attempt():
        actor = client.actor(actor_id)
        params = inspect.signature(actor.call).parameters
        kwargs: dict = {"run_input": run_input}
        if "run_timeout" in params:        # apify-client 3.x
            kwargs["run_timeout"] = timedelta(seconds=timeout)
        elif "timeout_secs" in params:     # apify-client 1.x
            kwargs["timeout_secs"] = timeout
        elif "timeout" in params:          # apify-client 2.x
            kwargs["timeout"] = timedelta(seconds=timeout)
        if max_items and "max_items" in params:   # hard cap enforced by Apify itself
            kwargs["max_items"] = int(max_items)
        run = actor.call(**kwargs)
        status = run_get(run, "status", "status")
        if str(status) != "SUCCEEDED":
            raise RuntimeError(f"{label}: Apify run ended with status {status}")
        items = list(client.dataset(run_get(run, "defaultDatasetId", "default_dataset_id")).iterate_items())
        return run, items

    try:
        return attempt()
    except Exception as e:  # noqa: BLE001
        log(f"{label} failed ({type(e).__name__}: {e}); retrying once in 20s")
        time.sleep(20)
        return attempt()


def ingest(raw: list[dict], normalizer, label: str, warnings: list[str]) -> list[dict]:
    errors = [i for i in raw if isinstance(i, dict) and (i.get("error") or i.get("errorDescription"))]
    if errors:
        msg = str(errors[0].get("errorDescription") or errors[0].get("error"))[:150]
        warnings.append(f"{label} returned {len(errors)} error item(s): {msg}")
    return [p for p in (normalizer(i) for i in raw if isinstance(i, dict)) if p]


def fetch_instagram(client, cfg: dict, cost: Cost, since: datetime, accounts: list[str], cap: int):
    a = cfg["apify"]
    hashtags = dedupe([clean_handle(h) for h in cfg["hashtags"]])
    accounts = dedupe([clean_handle(h) for h in accounts])
    warnings: list[str] = []
    if not hashtags and not accounts:
        return [], warnings
    want = len(hashtags) * int(cfg["hashtag_posts"]) + len(accounts) * int(cfg["account_posts"])
    scale = min(1.0, cap / want) if want else 1.0
    per_h = max(1, int(int(cfg["hashtag_posts"]) * scale))
    per_a = max(1, int(int(cfg["account_posts"]) * scale))
    log(f"Instagram: {len(hashtags)} hashtags x {per_h}, {len(accounts)} accounts x {per_a} (cap {cap})")

    raw: list[dict] = []
    if hashtags:
        try:
            run, items = apify_run(
                client, a["hashtag_actor"],
                {"hashtags": hashtags, "resultsType": "reels", "resultsLimit": per_h},
                "instagram hashtags", a["run_timeout_secs"], max_items=per_h * len(hashtags))
            cost.add("instagram hashtags", run, len(items), "hashtag")
            raw += items
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Instagram hashtag scrape failed: {type(e).__name__}: {str(e)[:200]}")
    if accounts:
        try:
            run, items = apify_run(
                client, a["reel_actor"],
                {"username": accounts, "resultsLimit": per_a,
                 "onlyPostsNewerThan": since.strftime("%Y-%m-%d")},
                "instagram accounts", a["run_timeout_secs"], max_items=per_a * len(accounts))
            cost.add("instagram accounts", run, len(items), "reel")
            raw += items
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Instagram account scrape failed: {type(e).__name__}: {str(e)[:200]}")
    if raw:
        log(f"Instagram sample item fields: {sorted(raw[0].keys())[:45]}")
    return ingest(raw, normalize_instagram, "Instagram", warnings), warnings


def fetch_tiktok(client, cfg: dict, cost: Cost, accounts: list[str], cap: int):
    tt, a = cfg["tiktok"], cfg["apify"]
    warnings: list[str] = []
    if not tt.get("enabled"):
        return [], warnings
    hashtags = dedupe([clean_handle(h) for h in tt["hashtags"]])
    accounts = dedupe([clean_handle(h) for h in accounts])
    queries = dedupe([str(q).strip() for q in tt["search_queries"]])
    n = len(hashtags) + len(accounts) + len(queries)
    if n == 0 or cap <= 0:
        return [], warnings
    per = max(1, min(int(tt["posts_per_source"]), cap // n))
    log(f"TikTok: {len(hashtags)} hashtags, {len(accounts)} accounts, {len(queries)} searches x {per} (cap {cap})")

    jobs = []
    if hashtags:
        jobs.append(("tiktok hashtags", {"hashtags": hashtags, "resultsPerPage": per}, per * len(hashtags)))
    if accounts:
        jobs.append(("tiktok accounts", {"profiles": accounts, "resultsPerPage": per, "profileSorting": "popular"},
                     per * len(accounts)))
    if queries:
        jobs.append(("tiktok searches", {"searchQueries": queries, "resultsPerPage": per}, per * len(queries)))
    raw: list[dict] = []
    for label, run_input, max_items in jobs:
        try:
            run, items = apify_run(client, a["tiktok_actor"], run_input, label, a["run_timeout_secs"],
                                   max_items=max_items)
            cost.add(label, run, len(items), "tiktok")
            raw += items
        except Exception as e:  # noqa: BLE001
            warnings.append(f"{label} failed: {type(e).__name__}: {str(e)[:200]}")
    if raw:
        log(f"TikTok sample item fields: {sorted(raw[0].keys())[:45]}")
    return ingest(raw, normalize_tiktok, "TikTok", warnings), warnings


def attach_followers(client, cfg: dict, posts: list[dict], cost: Cost) -> list[str]:
    """Instagram only: look up follower counts (TikTok and YouTube already include them)."""
    warnings: list[str] = []
    todo = [p for p in posts if p["platform"] == "instagram" and p["followers"] is None]
    owners = dedupe([p["owner"] for p in sorted(todo, key=lambda x: -x["views"]) if p["owner"]])
    owners = owners[: int(cfg["max_profile_lookups"])]
    if not owners:
        return warnings
    a = cfg["apify"]
    try:
        run, items = apify_run(client, a["profile_actor"], {"usernames": owners},
                               "profiles", a["run_timeout_secs"])
        cost.add("instagram profiles", run, len(items), "profile")
        followers = {}
        for it in items:
            u = str(it.get("username") or "").lower()
            f = it.get("followersCount")
            if u and isinstance(f, (int, float)) and f > 0:
                followers[u] = int(f)
        for p in todo:
            f = followers.get(p["owner"])
            if f:
                p["followers"] = f
                p["outlier"] = p["views"] / f
    except Exception as e:  # noqa: BLE001
        warnings.append(f"Follower lookup failed, outlier scores unavailable: {type(e).__name__}: {str(e)[:200]}")
    return warnings


# --------------------------------------------------------------------------- ranking + selection

def engagement(p: dict):
    """Share rate (shares / views). Without shares, like rate scaled by the typical send-to-like ratio."""
    if p["shares"] and p["views"]:
        return p["shares"] / p["views"]
    if not p["likes_hidden"]:
        return p["like_ratio"] * TYPICAL_SEND_TO_LIKE
    return None


def percentiles(values: dict) -> dict:
    ordered = sorted(values, key=values.get)
    n = len(ordered)
    return {k: (i / (n - 1) if n > 1 else 1.0) for i, k in enumerate(ordered)}


def make_rank(cfg: dict, cands: list[dict]):
    """Blend of outlier score and share rate, so a small account's breakout and a big account's
    share-magnet both rank well. Posts missing one measure are ranked on the other."""
    mode = cfg["rank_by"]
    out_pct = percentiles({p["id"]: p["outlier"] for p in cands if p["outlier"] is not None})
    eng_pct = percentiles({p["id"]: e for p in cands if (e := engagement(p)) is not None})

    def key(p: dict):
        o, e = out_pct.get(p["id"]), eng_pct.get(p["id"])
        if mode == "outlier":
            return (o if o is not None else -1.0, e or 0.0)
        if mode == "shares":
            return (e if e is not None else -1.0, o or 0.0)
        parts = [x for x in (o, e) if x is not None]
        return (sum(parts) / len(parts) if parts else -1.0, 0.0)

    return key, mode, sum(1 for p in cands if p["shares"])


def reject_reason(p: dict, t: dict, cfg: dict, book: HookBook) -> str | None:
    if not p["hook"]:
        return "no text on screen"
    if len(p["hook"].split()) > int(cfg["max_words"]):
        return "text too long"
    rel = p.get("relevance")
    if rel is None:                      # no Claude vision: keyword check; curated creators count as relevant
        rel = keyword_relevance(f"{p['hook']} {p['caption']}")
        if p["trusted"]:
            rel = max(rel, 7)
    p["fit"] = rel
    if rel < int(cfg["min_relevance"]):
        return "off-topic for your niche"
    if p.get("promo"):
        return "advert / call to action"
    if t["broll_only"] and p.get("layout") not in (None, "broll_text"):
        return "not b-roll"
    if book.clash(p["hook"]):
        return "repeat of an earlier hook"
    return None


def select(posts: list[dict], tiers: list[dict], cfg: dict, reader: CoverReader,
           book: HookBook, rank_key, now: datetime):
    """Fill the top N best-first: strictest tier first, then broader ones only for the gaps."""
    top_n = int(cfg["top_n"])
    chosen: list[dict] = []
    chosen_ids: set[str] = set()
    why: dict[str, str] = {}
    for idx, t in enumerate(tiers):
        cands = [p for p in posts if p["id"] not in chosen_ids and tier_ok(p, t, now)]
        cands.sort(key=rank_key, reverse=True)
        taken = 0
        for p in cands:
            if len(chosen) >= top_n:
                break
            reader.ensure(p)
            reason = reject_reason(p, t, cfg, book)
            if reason:
                why[p["id"]] = reason
                continue
            why.pop(p["id"], None)
            p["tier"] = idx
            chosen.append(p)
            chosen_ids.add(p["id"])
            book.remember(p["hook"], "another reel this week")
            taken += 1
        log(f"Tier {idx + 1} [{tier_label(t)}]: {len(cands)} candidates -> {taken} taken")
        if len(chosen) >= top_n:
            break
    return chosen, Counter(why.values())


# --------------------------------------------------------------------------- Discord

def age_text(ts: datetime | None) -> str:
    if ts is None:
        return "unknown"
    days = (datetime.now(timezone.utc) - ts).days
    return "today" if days <= 0 else "1 day ago" if days == 1 else f"{days} days ago"


def build_embed(rank: int, p: dict, thumb_name: str | None) -> dict:
    outlier = f"{p['outlier']:.1f}x" if p["outlier"] is not None else "n/a"
    likes = "Hidden" if p["likes_hidden"] else f"{human(p['likes'])} ({p['like_ratio'] * 100:.1f}%)"
    fields = [
        {"name": "Views", "value": human(p["views"]), "inline": True},
        {"name": "Likes", "value": likes, "inline": True},
        {"name": "Outlier score", "value": outlier, "inline": True},
    ]
    if p["shares"]:
        value = human(p["shares"])
        if p["likes"]:
            value += f" ({p['shares'] / p['likes'] * 100:.0f}% of likes)"
        fields.append({"name": "Shares", "value": value, "inline": True})
    if p["saves"]:
        fields.append({"name": "Saves", "value": human(p["saves"]), "inline": True})
    if p["comments"] is not None:
        fields.append({"name": "Comments", "value": human(p["comments"]), "inline": True})
    fields.append({"name": "Length", "value": f"{p['duration']:.0f}s" if p["duration"] else "unknown",
                   "inline": True})
    fit = p.get("relevance")
    footer = [x for x in (LAYOUT_LABELS.get(p.get("layout") or ""), p.get("category"),
                          f"niche fit {fit}/10" if fit is not None else None,
                          f"hook from {p['hook_source']}") if x]
    label = PLATFORM_LABELS.get(p["platform"], p["platform"])
    embed = {
        "title": f"#{rank} · {p['hook']}"[:256],
        "url": p["url"],
        "description": (f"{PLATFORM_ICONS.get(p['platform'], '')} {label} · @{p['owner'] or 'unknown'} · "
                        f"posted {age_text(p['ts'])}\n[Watch it]({p['url']})"),
        "color": 0x5865F2,
        "fields": fields,
        "footer": {"text": " · ".join(footer)},
    }
    if thumb_name:
        embed["thumbnail"] = {"url": f"attachment://{thumb_name}"}
    return embed


def embed_chars(e: dict) -> int:
    n = len(e.get("title", "")) + len(e.get("description", "")) + len(e.get("footer", {}).get("text", ""))
    for f in e.get("fields", []):
        n += len(f["name"]) + len(f["value"])
    return n


def chunk_items(items: list[dict], max_embeds: int = 10, max_chars: int = 5500) -> list[list[dict]]:
    """Split into messages respecting Discord's 10-embed and 6000-char limits."""
    chunks, cur, size = [], [], 0
    for it in items:
        s = embed_chars(it["embed"])
        if cur and (len(cur) >= max_embeds or size + s > max_chars):
            chunks.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += s
    if cur:
        chunks.append(cur)
    return chunks


def hook_embeds(hooks: list[dict]) -> list[dict]:
    """Fresh hooks as embeds (one embed per ~3800 characters)."""
    blocks = []
    for i, h in enumerate(hooks, 1):
        meta = " · ".join(x for x in (h["category"], h["share_trigger"]) if x)
        block = f"**{i}. {h['text']}**"
        if meta:
            block += f"\n*{meta}*"
        if h["broll"]:
            block += f"\n🎬 {h['broll']}"
        blocks.append(block)
    embeds, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > 3800:
            embeds.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + b
    if cur:
        embeds.append(cur)
    return [{"title": "FRESH HOOKS · 7-SEC B-ROLL" if k == 0 else "FRESH HOOKS (cont.)",
             "description": d, "color": 0x57F287,
             "footer": {"text": "Original, written in your style. None repeat your library or any past hook."}}
            for k, d in enumerate(embeds)]


def discord_post(webhook: str, content: str | None = None, embeds: list | None = None,
                 files: list[tuple[str, bytes, str]] | None = None) -> None:
    payload: dict = {}
    if content:
        payload["content"] = content[:1990]       # Discord's limit is 2000 characters
    if embeds:
        payload["embeds"] = embeds
    for _ in range(4):
        if files:
            payload["attachments"] = [{"id": i, "filename": f[0]} for i, f in enumerate(files)]
            r = requests.post(webhook, params={"wait": "true"},
                              data={"payload_json": json.dumps(payload)},
                              files={f"files[{i}]": f for i, f in enumerate(files)}, timeout=90)
        else:
            r = requests.post(webhook, params={"wait": "true"}, json=payload, timeout=30)
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 2))
            except Exception:  # noqa: BLE001
                wait = 2.0
            time.sleep(wait + 0.5)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Discord kept rate limiting the webhook")


def fmt_range(start: datetime, end: datetime) -> str:
    if start.year == end.year:
        return f"{start:%-d %b} – {end:%-d %b %Y}"
    return f"{start:%-d %b %Y} – {end:%-d %b %Y}"


def build_header(now, tiers, chosen, by_platform, n_candidates, cfg, rank_mode, shares_known,
                 reader, warnings) -> str:
    used = Counter(p["tier"] for p in chosen)
    widest = max((tiers[i]["days_back"] for i in used), default=tiers[0]["days_back"])
    scanned = " · ".join(f"{PLATFORM_LABELS[k]} {v}" for k, v in by_platform.items())
    lines = ["**CONTENT IDEAS**", fmt_range(now - timedelta(days=widest), now),
             f"Scanned {sum(by_platform.values())} videos ({scanned}) · {n_candidates} passed the basic filters"]
    if chosen:
        lines.append(f"Where the {len(chosen)} came from (best filters first):")
        for idx in sorted(used):
            lines.append(f"• {used[idx]}× {tier_label(tiers[idx])}")
        plats = Counter(PLATFORM_LABELS[p["platform"]] for p in chosen)
        lines.append("Platforms: " + " · ".join(f"{k} {v}" for k, v in plats.items()))
    if rank_mode == "outlier":
        lines.append("Ranked by outlier score (views ÷ followers).")
    elif rank_mode == "shares":
        lines.append("Ranked by share rate (shares ÷ views).")
    else:
        lines.append("Ranked by a blend of outlier score (views ÷ followers) and share rate."
                     + ("" if shares_known else " No share counts came back, so like rate stood in for them."))
    if not reader.key:
        lines.append("ℹ️ Add ANTHROPIC_API_KEY for niche-relevance checks, b-roll detection and fresh hooks.")
    lines += [f"⚠️ {w}" for w in warnings]
    return "\n".join(lines)


# --------------------------------------------------------------------------- main flow

def run() -> int:
    cfg = load_config()
    token = os.getenv("APIFY_TOKEN", "").strip()
    webhook = os.getenv("DISCORD_WEBHOOK", "").strip()
    if not token:
        raise RuntimeError("APIFY_TOKEN secret is missing")
    if not webhook:
        raise RuntimeError("DISCORD_WEBHOOK secret is missing")

    from apify_client import ApifyClient
    client = ApifyClient(token)

    now = datetime.now(ZoneInfo(cfg["timezone"]))
    tiers = cfg["tiers"]
    env = envelope(tiers)
    since = now - timedelta(days=env["days_back"])
    cost = Cost(cfg["apify"]["est_usd_per_1000"])
    sent, history, creators = load_state()

    # Who to scrape: your accounts, the example creators, and creators that won in earlier weeks.
    configured_ig = dedupe([clean_handle(x) for x in [*cfg["accounts"], *cfg["seed_accounts"]]])
    auto_ig = auto_creators(creators, "instagram", set(configured_ig), int(cfg["auto_creators"]))
    configured_tt = dedupe([clean_handle(x) for x in [*cfg["tiktok"]["accounts"], *cfg["tiktok"]["seed_accounts"]]])
    auto_tt = auto_creators(creators, "tiktok", set(configured_tt), int(cfg["auto_creators"]))

    cap = int(cfg["max_posts_total"])
    tt_cap = int(cap * 0.4) if cfg["tiktok"].get("enabled") else 0
    posts_by_id: dict[str, dict] = {}
    warnings: list[str] = []

    ig_posts, w = fetch_instagram(client, cfg, cost, since, configured_ig + auto_ig, cap - tt_cap)
    warnings += w
    tt_posts, w = fetch_tiktok(client, cfg, cost, configured_tt + auto_tt, tt_cap)
    warnings += w
    yt_posts, w, _units = fetch_youtube(cfg, since)
    warnings += w

    trusted = {"instagram": set(configured_ig + auto_ig), "tiktok": set(configured_tt + auto_tt), "youtube": set()}
    for p in ig_posts + tt_posts + yt_posts:
        p["trusted"] = p["owner"] in trusted[p["platform"]]
        posts_by_id.setdefault(p["id"], p)
    posts = list(posts_by_id.values())
    by_platform = Counter(p["platform"] for p in posts)
    log(f"Scraped {len(posts)} unique videos: {dict(by_platform)}")

    if not posts:
        detail = "\n".join(f"• {w}" for w in warnings) or "• No error was raised; the scrapers just returned nothing."
        discord_post(webhook, content=(
            f"⚠️ **Content ideas bot:** no videos came back.\n{detail}\n"
            f"Check the names in config.json and the Apify run history."))
        return 1

    no_views = sum(1 for p in posts if p["views"] == 0)
    if no_views == len(posts):
        warnings.append("No view counts came back at all, so nothing can pass a views filter. "
                        "An Apify actor may have changed its output.")

    sent_set = set(sent)
    candidates = prefilter(posts, tiers, now, sent_set)
    log(f"{len(candidates)} posts pass the loosest filters and haven't been sent")
    log("Funnel (best tier):  " + funnel(posts, tiers[0], now, sent_set))
    log("Funnel (loosest):    " + funnel(posts, {**env}, now, sent_set))

    if candidates:
        warnings += attach_followers(client, cfg, candidates, cost)

    projected = cost.total * WEEKS_PER_MONTH
    credit = float(cfg["apify"]["monthly_credit_usd"])
    log(f"Apify cost this run: ${cost.total:.4f} ({'estimated' if cost.estimated else 'reported'}). "
        f"Weekly projection: ~${projected:.2f}/month vs ${credit:.2f} free credit.")
    if projected > credit:
        warnings.append(f"Projected Apify spend ~${projected:.2f}/month exceeds your ${credit:.2f} free credit. "
                        f"Lower max_posts_total in config.json.")

    library = load_library()
    book = HookBook(library, history)
    reader = CoverReader(cfg, library)
    rank_key, rank_mode, shares_known = make_rank(cfg, candidates)
    chosen, rejected = (select(candidates, tiers, cfg, reader, book, rank_key, now)
                        if candidates else ([], Counter()))
    log(f"Cover reads used: {reader.used} ({reader.mode}); shares known for {shares_known}/{len(candidates)}")
    log(f"Rejected after reading covers: {dict(rejected)}")

    # Fresh original hooks, written even when no reels qualified.
    fresh, fresh_note = [], ""
    n_fresh = int(cfg["fresh_hooks"])
    if n_fresh > 0 and reader.key:
        try:
            fresh, fresh_note = generate_hooks(cfg, book, chosen, history, n_fresh)
            log(f"Fresh hooks: {len(fresh)} accepted. {fresh_note}")
            if len(fresh) < n_fresh:
                warnings.append(f"Only {len(fresh)} of {n_fresh} fresh hooks passed the repeat/brand checks.")
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Hook writing failed: {type(e).__name__}: {str(e)[:200]}")

    all_shares = sum(1 for p in posts if p["shares"])
    header = build_header(now, tiers, chosen, by_platform, len(candidates), cfg, rank_mode, all_shares,
                          reader, warnings)
    reject_text = ", ".join(f"{k} ({v})" for k, v in rejected.items())
    if not chosen:
        discord_post(webhook, content=(
            f"{header}\nNo new videos passed the filters, even the broadest.\n"
            f"Where they dropped out: {funnel(posts, env, now, sent_set)}\n"
            + (f"Rejected after reading covers: {reject_text}\n" if reject_text else "")
            + "Add more hashtags or accounts in config.json (accounts of big creators work best)."))
    else:
        if len(chosen) < int(cfg["top_n"]):
            header += f"\nOnly {len(chosen)} {'video' if len(chosen) == 1 else 'videos'} passed all filters."
            if reject_text:
                header += f"\nRejected after reading covers: {reject_text}"
        discord_post(webhook, content=header)

        items = []
        for rank, p in enumerate(chosen, 1):
            thumb, name = p.get("thumb"), None
            if thumb:
                ext = {"image/png": "png", "image/webp": "webp"}.get(sniff_mime(thumb), "jpg")
                name = f"video_{rank}.{ext}"
            items.append({"embed": build_embed(rank, p, name),
                          "file": (name, thumb, sniff_mime(thumb)) if thumb else None})
        for chunk in chunk_items(items):
            discord_post(webhook, embeds=[c["embed"] for c in chunk],
                         files=[c["file"] for c in chunk if c["file"]] or None)
            time.sleep(1)

    for emb in hook_embeds(fresh) if fresh else []:
        discord_post(webhook, embeds=[emb])
        time.sleep(1)

    for p in chosen:
        if p["owner"]:
            key = f"{p['platform']}:{p['owner']}"
            creators[key] = creators.get(key, 0) + 1
    save_state(sent + [p["id"] for p in chosen],
               history + [p["hook"] for p in chosen] + [h["text"] for h in fresh],
               creators, int(cfg["history_keep"]))
    log(f"Posted {len(chosen)} videos and {len(fresh)} fresh hooks; state saved to sent.json")
    return 0


def main() -> int:
    secrets = [os.getenv(k, "").strip() for k in
               ("APIFY_TOKEN", "DISCORD_WEBHOOK", "ANTHROPIC_API_KEY", "YOUTUBE_API_KEY")]
    try:
        return run()
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        for s in secrets:
            if s:
                tb = tb.replace(s, "***")
        print(tb, file=sys.stderr, flush=True)
        webhook = os.getenv("DISCORD_WEBHOOK", "").strip()
        if webhook:
            try:
                msg = str(e)
                for s in secrets:
                    if s:
                        msg = msg.replace(s, "***")
                discord_post(webhook, content=(
                    f"⚠️ **Content ideas bot failed**\n`{type(e).__name__}`: {msg[:400]}\n```\n{tb[-1100:]}\n```"))
            except Exception as e2:  # noqa: BLE001
                print(f"Could not post error to Discord: {e2}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
