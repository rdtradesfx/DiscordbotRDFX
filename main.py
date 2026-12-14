#!/usr/bin/env python3
"""
Weekly viral Instagram text-on-screen reel finder -> Discord, plus fresh original hooks.

Flow: Apify scrape -> filter tiers (best first, then broader) -> follower lookup -> rank
      -> read cover frames (text, b-roll or not, topic) -> top N to Discord
      -> write original hooks in Ryan's style (never repeating) -> remember what was sent.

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

from hooks import (CoverReader, HookBook, generate_hooks, human, load_library, sniff_mime)

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SENT_PATH = ROOT / "sent.json"
SENT_KEEP = 3000          # how many post IDs to remember
WEEKS_PER_MONTH = 4.35

# Best-first. A reel is taken from the first tier it qualifies for; later tiers only fill the gaps.
DEFAULT_TIERS = [
    {"min_views": 100000, "min_like_ratio": 0.03, "days_back": 30, "max_duration": 20},
    {"min_views": 50000, "min_like_ratio": 0.03, "days_back": 30, "max_duration": 30},
    {"min_views": 100000, "min_like_ratio": 0.02, "days_back": 60, "max_duration": 30},
    {"min_views": 25000, "min_like_ratio": 0.02, "days_back": 30, "max_duration": 45},
    {"min_views": 25000, "min_like_ratio": 0.02, "days_back": 90, "max_duration": 60, "broll_only": False},
    {"min_views": 10000, "min_like_ratio": 0.0, "days_back": 90, "max_duration": 90, "broll_only": False},
]

DEFAULTS = {
    "hashtags": [],
    "accounts": [],
    "max_posts_total": 300,
    "tiers": DEFAULT_TIERS,
    "broll_only": True,            # skip talking heads / memes / screen recordings (needs ANTHROPIC_API_KEY)
    "require_screen_text": True,   # skip reels whose cover has no overlaid text
    "rank_by": "auto",             # auto | outlier | shares
    "max_words": 30,
    "top_n": 10,
    "fresh_hooks": 10,             # original hooks written per run (needs ANTHROPIC_API_KEY); 0 = off
    "hook_max_words": 30,
    "history_keep": 600,
    "max_profile_lookups": 80,
    "max_ocr_images": 150,
    "vision_model": "claude-haiku-5-5",
    "hook_model": "claude-sonnet-5-5",
    "timezone": "Europe/London",
    "apify": {
        "hashtag_actor": "apify/instagram-hashtag-scraper",
        "reel_actor": "apify/instagram-reel-scraper",
        "profile_actor": "apify/instagram-profile-scraper",
        "monthly_credit_usd": 5.0,
        "est_usd_per_1000": {"hashtag": 2.3, "reel": 2.6, "profile": 2.6},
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
    cfg["apify"] = {**DEFAULTS["apify"], **user.get("apify", {})}
    cfg["apify"]["est_usd_per_1000"] = {
        **DEFAULTS["apify"]["est_usd_per_1000"],
        **user.get("apify", {}).get("est_usd_per_1000", {}),
    }
    cfg["tiers"] = normalise_tiers(user.get("tiers") or DEFAULT_TIERS, cfg)
    return cfg


def load_state() -> tuple[list[str], list[str]]:
    try:
        data = json.loads(SENT_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    if isinstance(data, list):
        data = {"sent": data}
    return [str(x) for x in data.get("sent", [])], [str(x) for x in data.get("hooks", [])]


def save_state(ids: list[str], hooks: list[str], keep_hooks: int) -> None:
    SENT_PATH.write_text(json.dumps({"sent": ids[-SENT_KEEP:], "hooks": hooks[-keep_hooks:]},
                                    indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def clean_handle(s: str) -> str:
    return re.sub(r"\s+", "", str(s)).lstrip("#@").lower()


def dedupe(seq):
    seen, out = set(), []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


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


def parse_ts(v):
    if not v:
        return None
    if isinstance(v, (int, float)):
        v = v / 1000 if v > 1e11 else v      # tolerate millisecond timestamps
        return datetime.fromtimestamp(v, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def to_int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def to_float(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def normalize(item: dict) -> dict | None:
    pid = str(item.get("shortCode") or item.get("code") or item.get("id") or "").strip()
    if not pid:
        return None
    views = max(to_int(item.get("videoPlayCount")), to_int(item.get("playCount")),
                to_int(item.get("igPlayCount")), to_int(item.get("videoViewCount")),
                to_int(item.get("viewsCount")))
    raw_likes = item.get("likesCount")
    hidden = raw_likes is None or to_int(raw_likes) < 0
    likes = 0 if hidden else to_int(raw_likes)
    shares = max(to_int(item.get("sharesCount")), to_int(item.get("reshareCount")),
                 to_int(item.get("shareCount")))
    comments = item.get("commentsCount")
    is_video = (
        str(item.get("type", "")).lower() == "video"
        or str(item.get("productType", "")).lower() in ("clips", "reels")
        or bool(item.get("videoUrl")) or bool(item.get("isVideo")) or views > 0
    )
    owner = (item.get("ownerUsername") or (item.get("owner") or {}).get("username") or "").lower()
    return {
        "id": pid,
        "url": item.get("url") or f"https://www.instagram.com/reel/{pid}/",
        "caption": item.get("caption") or "",
        "display_url": item.get("displayUrl") or item.get("thumbnailUrl") or "",
        "views": views,
        "likes": likes,
        "likes_hidden": hidden,
        "like_ratio": likes / views if views else 0.0,
        "shares": shares or None,
        "comments": to_int(comments) if comments is not None and to_int(comments) >= 0 else None,
        "duration": to_float(item.get("videoDuration") or item.get("duration")),
        "ts": parse_ts(item.get("timestamp") or item.get("takenAtTimestamp")),
        "owner": owner,
        "is_video": is_video,
        "followers": None,
        "outlier": None,
    }


def fetch_posts(client, cfg: dict, cost: Cost, since: datetime):
    a = cfg["apify"]
    hashtags = dedupe([clean_handle(h) for h in cfg["hashtags"]])
    accounts = dedupe([clean_handle(h) for h in cfg["accounts"]])
    n_sources = len(hashtags) + len(accounts)
    if n_sources == 0:
        raise ValueError("config.json has no hashtags or accounts")
    per_source = max(1, int(cfg["max_posts_total"]) // n_sources)
    log(f"Sources: {len(hashtags)} hashtags, {len(accounts)} accounts, up to {per_source} posts each "
        f"(cap {cfg['max_posts_total']} total)")

    raw: list[dict] = []
    warnings: list[str] = []

    if hashtags:
        try:
            run, items = apify_run(
                client, a["hashtag_actor"],
                {"hashtags": hashtags, "resultsType": "reels", "resultsLimit": per_source},
                "hashtags", a["run_timeout_secs"], max_items=per_source * len(hashtags))
            cost.add("hashtags", run, len(items), "hashtag")
            raw += items
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Hashtag scrape failed: {type(e).__name__}: {str(e)[:200]}")

    if accounts:
        try:
            run, items = apify_run(
                client, a["reel_actor"],
                {"username": accounts, "resultsLimit": per_source,
                 "onlyPostsNewerThan": since.strftime("%Y-%m-%d")},
                "accounts", a["run_timeout_secs"], max_items=per_source * len(accounts))
            cost.add("accounts", run, len(items), "reel")
            raw += items
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Account scrape failed: {type(e).__name__}: {str(e)[:200]}")

    if raw:
        log(f"Sample item fields: {sorted(raw[0].keys())[:45]}")
    errors = [i for i in raw if i.get("error") or i.get("errorDescription")]
    if errors:
        msg = str(errors[0].get("errorDescription") or errors[0].get("error"))[:150]
        warnings.append(f"Apify returned {len(errors)} error item(s): {msg}")

    posts: dict[str, dict] = {}
    for item in raw:
        p = normalize(item)
        if p and p["id"] not in posts:
            posts[p["id"]] = p
    no_views = sum(1 for p in posts.values() if p["views"] == 0)
    if posts and no_views == len(posts):
        warnings.append("The scraper returned no view counts at all, so nothing can pass a views filter. "
                        "The Apify actor may have changed its output.")
    log(f"Scraped {len(raw)} items -> {len(posts)} unique posts ({no_views} without view counts)")
    return list(posts.values()), warnings


def attach_followers(client, cfg: dict, posts: list[dict], cost: Cost) -> list[str]:
    """Look up follower counts for the owners of surviving posts (one profile-scraper run)."""
    warnings: list[str] = []
    owners = dedupe([p["owner"] for p in sorted(posts, key=lambda x: -x["views"]) if p["owner"]])
    owners = owners[: int(cfg["max_profile_lookups"])]
    if not owners:
        return warnings
    a = cfg["apify"]
    try:
        run, items = apify_run(client, a["profile_actor"], {"usernames": owners},
                               "profiles", a["run_timeout_secs"])
        cost.add("profiles", run, len(items), "profile")
        followers = {}
        for it in items:
            u = str(it.get("username") or "").lower()
            f = it.get("followersCount")
            if u and isinstance(f, (int, float)) and f > 0:
                followers[u] = int(f)
        for p in posts:
            f = followers.get(p["owner"])
            if f:
                p["followers"] = f
                p["outlier"] = p["views"] / f
    except Exception as e:  # noqa: BLE001
        warnings.append(f"Follower lookup failed, outlier scores unavailable: {type(e).__name__}: {str(e)[:200]}")
    return warnings


# --------------------------------------------------------------------------- ranking + selection

def make_rank(cfg: dict, cands: list[dict]):
    """Share rate first when the scraper returns shares for most reels, else outlier score."""
    with_shares = sum(1 for p in cands if p["shares"])
    use_shares = cfg["rank_by"] == "shares" or (
        cfg["rank_by"] == "auto" and cands and with_shares / len(cands) >= 0.6)

    def key(p: dict):
        share_rate = (p["shares"] / p["views"]) if p["shares"] and p["views"] else 0.0
        outlier = p["outlier"] if p["outlier"] is not None else -1.0
        return (share_rate, outlier) if use_shares else (outlier, share_rate)

    return key, bool(use_shares), with_shares


def reject_reason(p: dict, t: dict, cfg: dict, book: HookBook) -> str | None:
    if not p["hook"]:
        return "no text on screen"
    if len(p["hook"].split()) > int(cfg["max_words"]):
        return "text too long"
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
        fields.append({"name": "Shares", "value": f"{human(p['shares'])} ({p['shares'] / p['views'] * 100:.2f}%)",
                       "inline": True})
    if p["comments"] is not None:
        fields.append({"name": "Comments", "value": human(p["comments"]), "inline": True})
    fields.append({"name": "Length", "value": f"{p['duration']:.0f}s" if p["duration"] else "unknown",
                   "inline": True})
    footer = [x for x in (LAYOUT_LABELS.get(p.get("layout") or ""), p.get("category"),
                          f"hook from {p['hook_source']}") if x]
    embed = {
        "title": f"#{rank} · {p['hook']}"[:256],
        "url": p["url"],
        "description": f"@{p['owner'] or 'unknown'} · posted {age_text(p['ts'])}\n[Watch reel]({p['url']})",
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


def build_header(now, tiers, chosen, scanned, n_candidates, use_shares, with_shares,
                 reader, cfg, warnings) -> str:
    used = Counter(p["tier"] for p in chosen)
    widest = max((tiers[i]["days_back"] for i in used), default=tiers[0]["days_back"])
    lines = ["**CONTENT IDEAS**", fmt_range(now - timedelta(days=widest), now),
             f"Scanned {scanned} reels · {n_candidates} passed the basic filters"]
    if chosen:
        lines.append(f"Where the {len(chosen)} came from (best filters first):")
        for idx in sorted(used):
            lines.append(f"• {used[idx]}× {tier_label(tiers[idx])}")
    if use_shares:
        lines.append("Ranked by share rate, then outlier score (views ÷ followers).")
    else:
        lines.append("Ranked by outlier score (views ÷ followers)."
                     + ("" if with_shares else " This scraper returned no share counts."))
    if not reader.key:
        lines.append("ℹ️ Add ANTHROPIC_API_KEY to detect b-roll clips, tag topics and get fresh hooks.")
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
    cost = Cost(cfg["apify"]["est_usd_per_1000"])

    posts, warnings = fetch_posts(client, cfg, cost, now - timedelta(days=env["days_back"]))
    if not posts:
        detail = "\n".join(f"• {w}" for w in warnings) or "• No error was raised; the scrapers just returned no reels."
        discord_post(webhook, content=(
            f"⚠️ **Content ideas bot:** Apify returned no posts.\n{detail}\n"
            f"Check the hashtag/account names in config.json and the Apify run history."))
        return 1

    sent, history = load_state()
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
    reader = CoverReader(cfg)
    rank_key, use_shares, with_shares = make_rank(cfg, candidates)
    chosen, rejected = select(candidates, tiers, cfg, reader, book, rank_key, now) if candidates else ([], Counter())
    log(f"Cover reads used: {reader.used} ({reader.mode}); shares known for {with_shares}/{len(candidates)}")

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

    header = build_header(now, tiers, chosen, len(posts), len(candidates), use_shares,
                          sum(1 for p in posts if p["shares"]), reader, cfg, warnings)
    if not chosen:
        discord_post(webhook, content=(
            f"{header}\nNo new reels passed the filters, even the broadest.\n"
            f"Where they dropped out: {funnel(posts, env, now, sent_set)}\n"
            + (f"Rejected after reading covers: {', '.join(f'{k} ({v})' for k, v in rejected.items())}\n"
               if rejected else "")
            + "Add more hashtags or accounts in config.json (accounts of big creators work best)."))
    else:
        if len(chosen) < int(cfg["top_n"]):
            header += f"\nOnly {len(chosen)} {'reel' if len(chosen) == 1 else 'reels'} passed all filters."
            if rejected:
                header += "\nRejected after reading covers: " + ", ".join(f"{k} ({v})" for k, v in rejected.items())
        discord_post(webhook, content=header)

        items = []
        for rank, p in enumerate(chosen, 1):
            thumb, name = p.get("thumb"), None
            if thumb:
                ext = {"image/png": "png", "image/webp": "webp"}.get(sniff_mime(thumb), "jpg")
                name = f"reel_{rank}.{ext}"
            items.append({"embed": build_embed(rank, p, name),
                          "file": (name, thumb, sniff_mime(thumb)) if thumb else None})
        for chunk in chunk_items(items):
            discord_post(webhook, embeds=[c["embed"] for c in chunk],
                         files=[c["file"] for c in chunk if c["file"]] or None)
            time.sleep(1)

    for emb in hook_embeds(fresh) if fresh else []:
        discord_post(webhook, embeds=[emb])
        time.sleep(1)

    save_state(sent + [p["id"] for p in chosen],
               history + [p["hook"] for p in chosen] + [h["text"] for h in fresh],
               int(cfg["history_keep"]))
    log(f"Posted {len(chosen)} reels and {len(fresh)} fresh hooks; state saved to sent.json")
    return 0


def main() -> int:
    secrets = [os.getenv("APIFY_TOKEN", "").strip(), os.getenv("DISCORD_WEBHOOK", "").strip(),
               os.getenv("ANTHROPIC_API_KEY", "").strip()]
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
                msg = str(e).replace(webhook, "***")[:400]
                discord_post(webhook, content=(
                    f"⚠️ **Content ideas bot failed**\n`{type(e).__name__}`: {msg}\n```\n{tb[-1100:]}\n```"))
            except Exception as e2:  # noqa: BLE001
                print(f"Could not post error to Discord: {e2}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
