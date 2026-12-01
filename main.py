#!/usr/bin/env python3
"""
Weekly viral Instagram text-on-screen reel finder -> Discord.

Flow: Apify scrape -> filter -> follower lookup -> rank by outlier score
      -> OCR cover frames (hook) -> post top N to Discord -> remember sent IDs.

See README.md for setup.
"""
from __future__ import annotations

import base64
import inspect
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
SENT_PATH = ROOT / "sent.json"
SENT_KEEP = 3000          # how many post IDs to remember
WEEKS_PER_MONTH = 4.35

DEFAULTS = {
    "hashtags": [],
    "accounts": [],
    "max_posts_total": 300,
    "days_back": 7,
    "views_floors": [100000, 50000, 25000],
    "min_like_ratio": 0.03,
    "max_words": 25,
    "top_n": 10,
    "max_profile_lookups": 80,
    "max_ocr_images": 150,
    "claude_model": "claude-haiku-5-5",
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


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- config / state

def load_config() -> dict:
    user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg = {**DEFAULTS, **user}
    cfg["apify"] = {**DEFAULTS["apify"], **user.get("apify", {})}
    cfg["apify"]["est_usd_per_1000"] = {
        **DEFAULTS["apify"]["est_usd_per_1000"],
        **user.get("apify", {}).get("est_usd_per_1000", {}),
    }
    cfg["views_floors"] = sorted({int(x) for x in cfg["views_floors"]}, reverse=True)
    return cfg


def load_sent() -> list[str]:
    try:
        data = json.loads(SENT_PATH.read_text(encoding="utf-8"))
        return [str(x) for x in data.get("sent", [])]
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_sent(ids: list[str]) -> None:
    SENT_PATH.write_text(json.dumps({"sent": ids[-SENT_KEEP:]}, indent=2) + "\n", encoding="utf-8")


def clean_handle(s: str) -> str:
    return re.sub(r"\s+", "", str(s)).lstrip("#@").lower()


def dedupe(seq):
    seen, out = set(), []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


# --------------------------------------------------------------------------- Apify

class Cost:
    """Tracks Apify spend. Uses Apify's reported usage when available, else an estimate."""

    def __init__(self, est_rates: dict):
        self.total = 0.0
        self.est = est_rates
        self.estimated = False

    def add(self, label: str, run: dict | None, n_items: int, kind: str) -> None:
        reported = run_get(run, "usageTotalUsd", "usage_total_usd")
        estimate = n_items / 1000 * self.est[kind]
        # Pay-per-result actors can report 0 platform usage, so never go below the estimate.
        if reported is None or float(reported) < estimate:
            actual, tag = estimate, "estimated"
            self.estimated = True
        else:
            actual, tag = float(reported), "reported by Apify"
        self.total += float(actual)
        log(f"Apify cost [{label}]: ${float(actual):.4f} ({tag}, {n_items} items)")


def run_get(run, camel: str, snake: str):
    """Read a field from an Apify run, whether the client returns a dict (old) or a model (new)."""
    if run is None:
        return None
    if isinstance(run, dict):
        return run.get(camel)
    return getattr(run, snake, None)


def apify_run(client, actor_id: str, run_input: dict, label: str, timeout: int,
              max_items: int | None = None):
    """Run an actor and return (run, items). Retries once on failure.

    Works across apify-client versions (the timeout argument was renamed twice).
    """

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
        if status != "SUCCEEDED":
            raise RuntimeError(f"{label}: Apify run ended with status {status}")
        dataset_id = run_get(run, "defaultDatasetId", "default_dataset_id")
        items = list(client.dataset(dataset_id).iterate_items())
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
        return datetime.fromtimestamp(v, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def normalize(item: dict) -> dict | None:
    pid = str(item.get("shortCode") or item.get("id") or "").strip()
    if not pid:
        return None
    is_video = (
        str(item.get("type", "")).lower() == "video"
        or str(item.get("productType", "")).lower() in ("clips", "reels")
        or bool(item.get("videoUrl"))
    )
    views = int(item.get("videoPlayCount") or item.get("videoViewCount") or 0)
    likes = max(0, int(item.get("likesCount") or 0))  # -1 means hidden
    owner = (item.get("ownerUsername") or (item.get("owner") or {}).get("username") or "").lower()
    return {
        "id": pid,
        "url": item.get("url") or f"https://www.instagram.com/reel/{pid}/",
        "caption": item.get("caption") or "",
        "display_url": item.get("displayUrl") or item.get("thumbnailUrl") or "",
        "views": views,
        "likes": likes,
        "like_ratio": likes / views if views else 0.0,
        "ts": parse_ts(item.get("timestamp")),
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

    posts: dict[str, dict] = {}
    for item in raw:
        p = normalize(item)
        if p and p["id"] not in posts:
            posts[p["id"]] = p
    log(f"Scraped {len(raw)} items -> {len(posts)} unique posts")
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


# --------------------------------------------------------------------------- filters

def prefilter(posts: list[dict], cfg: dict, since: datetime, sent: set[str]) -> list[dict]:
    lowest = min(cfg["views_floors"])
    out = []
    for p in posts:
        if p["id"] in sent or not p["is_video"]:
            continue
        if p["ts"] is None or p["ts"] < since.astimezone(timezone.utc):
            continue
        if p["views"] < lowest or p["like_ratio"] < float(cfg["min_like_ratio"]):
            continue
        out.append(p)
    return out


def outlier_key(p: dict) -> float:
    return p["outlier"] if p["outlier"] is not None else -1.0


# --------------------------------------------------------------------------- hook / OCR

def download(url: str) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        return r.content or None
    except Exception as e:  # noqa: BLE001
        log(f"Thumbnail download failed: {type(e).__name__}: {str(e)[:120]}")
        return None


def sniff_mime(b: bytes) -> str:
    if b[:2] == b"\xff\xd8":
        return "image/jpeg"
    if b[:4] == b"\x89PNG":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


class Ocr:
    """Claude vision if ANTHROPIC_API_KEY is set, otherwise easyocr (with easyocr as fallback)."""

    PROMPT = ("This is the cover frame of an Instagram reel. Transcribe the text overlaid on the image "
              "exactly as written, in reading order, as plain text. Ignore watermarks, usernames and "
              "app UI elements. If there is no overlaid text, reply with exactly NONE.")

    def __init__(self, cfg: dict):
        self.key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        self.model = cfg["claude_model"]
        self.max = int(cfg["max_ocr_images"])
        self.used = 0
        self._claude = None
        self._reader = None

    def has_budget(self) -> bool:
        return self.used < self.max

    def read(self, image: bytes) -> str:
        self.used += 1
        if self.key:
            try:
                return self._claude_read(image)
            except Exception as e:  # noqa: BLE001
                log(f"Claude vision failed ({type(e).__name__}: {str(e)[:120]}); falling back to easyocr")
        return self._easyocr_read(image)

    def _claude_read(self, image: bytes) -> str:
        if self._claude is None:
            import anthropic
            self._claude = anthropic.Anthropic(api_key=self.key)
        msg = self._claude.messages.create(
            model=self.model, max_tokens=300,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": sniff_mime(image),
                                             "data": base64.b64encode(image).decode()}},
                {"type": "text", "text": self.PROMPT},
            ]}])
        text = "".join(getattr(b, "text", "") for b in msg.content).strip()
        return "" if text.upper().startswith("NONE") else text

    def _easyocr_read(self, image: bytes) -> str:
        if self._reader is None:
            import easyocr
            self._reader = easyocr.Reader(["en"], gpu=False, verbose=False)
        return " ".join(self._reader.readtext(image, detail=0, paragraph=True))


def squash(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def ensure_hook(p: dict, ocr: Ocr) -> None:
    """Sets p['hook'], p['hook_source'], p['thumb']. Safe to call repeatedly."""
    if "hook" in p:
        return
    p["thumb"] = download(p["display_url"])
    text = ""
    if p["thumb"] and ocr.has_budget():
        try:
            text = squash(ocr.read(p["thumb"]))
        except Exception as e:  # noqa: BLE001
            log(f"OCR failed for {p['id']}: {type(e).__name__}: {str(e)[:120]}")
    if text:
        p["hook"], p["hook_source"] = text, "on-screen text"
        return
    first = next((ln for ln in p["caption"].splitlines() if ln.strip()), "")
    p["hook"] = squash(re.sub(r"#\w+", "", first))
    p["hook_source"] = "caption"


def hook_ok(p: dict, max_words: int) -> bool:
    n = len(p["hook"].split())
    return 1 <= n <= max_words


def select(posts: list[dict], cfg: dict, ocr: Ocr):
    """Step the views floor down until top_n reels pass every filter. Returns (chosen, floor_used)."""
    top_n = int(cfg["top_n"])
    chosen, used = [], None
    for floor in cfg["views_floors"]:
        cands = [p for p in posts if p["views"] >= floor]
        cands.sort(key=outlier_key, reverse=True)
        out = []
        for p in cands:
            ensure_hook(p, ocr)
            if hook_ok(p, int(cfg["max_words"])):
                out.append(p)
            if len(out) >= top_n:
                break
        chosen, used = out, floor
        log(f"Floor {floor:,}: {len(cands)} candidates -> {len(out)} passed")
        if len(out) >= top_n:
            break
    return chosen, used


# --------------------------------------------------------------------------- Discord

def human(n: float) -> str:
    n = float(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return f"{int(n)}"


def build_embed(rank: int, p: dict, thumb_name: str | None) -> dict:
    outlier = f"{p['outlier']:.1f}x" if p["outlier"] is not None else "n/a"
    embed = {
        "title": f"#{rank} · {p['hook']}"[:256],
        "url": p["url"],
        "description": f"@{p['owner'] or 'unknown'} · [Watch reel]({p['url']})",
        "color": 0x5865F2,
        "fields": [
            {"name": "Views", "value": human(p["views"]), "inline": True},
            {"name": "Likes", "value": f"{human(p['likes'])} ({p['like_ratio'] * 100:.1f}%)", "inline": True},
            {"name": "Outlier score", "value": outlier, "inline": True},
        ],
        "footer": {"text": f"Hook from {p['hook_source']}"},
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


def discord_post(webhook: str, content: str | None = None, embeds: list | None = None,
                 files: list[tuple[str, bytes, str]] | None = None) -> None:
    payload: dict = {}
    if content:
        payload["content"] = content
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
    since = now - timedelta(days=int(cfg["days_back"]))
    cost = Cost(cfg["apify"]["est_usd_per_1000"])

    posts, warnings = fetch_posts(client, cfg, cost, since)
    if not posts:
        detail = "\n".join(f"• {w}" for w in warnings) or "• No error was raised; the scrapers just returned no reels."
        discord_post(webhook, content=f"⚠️ **Content ideas bot:** Apify returned no posts.\n{detail}")
        return 1

    sent = load_sent()
    candidates = prefilter(posts, cfg, since, set(sent))
    log(f"{len(candidates)} posts pass age/video/views/like-ratio filters (not already sent)")

    if candidates:
        warnings += attach_followers(client, cfg, candidates, cost)

    projected = cost.total * WEEKS_PER_MONTH
    credit = float(cfg["apify"]["monthly_credit_usd"])
    kind = "estimated" if cost.estimated else "reported"
    log(f"Apify cost this run: ${cost.total:.4f} ({kind}). "
        f"Weekly projection: ~${projected:.2f}/month vs ${credit:.2f} free credit.")
    if projected > credit:
        warnings.append(f"Projected Apify spend ~${projected:.2f}/month exceeds your ${credit:.2f} free credit. "
                        f"Lower max_posts_total in config.json.")

    ocr = Ocr(cfg)
    chosen, floor = select(candidates, cfg, ocr) if candidates else ([], cfg["views_floors"][0])
    log(f"OCR/vision calls used: {ocr.used}")

    top_n = int(cfg["top_n"])
    top_floor = cfg["views_floors"][0]
    header = f"**CONTENT IDEAS**\n{fmt_range(since, now)}"

    if not chosen:
        discord_post(webhook, content=(
            f"{header}\nNo new reels passed the filters this week (even at {human(floor)}+ views). "
            f"Try adding more accounts or hashtags in config.json."
            + ("".join(f"\n⚠️ {w}" for w in warnings))))
        return 0

    note = f"\nViews floor: {human(floor)}+ · Likes/views ≥ {float(cfg['min_like_ratio']) * 100:.0f}% · ranked by outlier score"
    if floor != top_floor:
        note += f"\nFloor lowered from {human(top_floor)} to {human(floor)} to find enough reels."
    if len(chosen) < top_n:
        note += f"\nOnly {len(chosen)} reels passed all filters."
    note += "".join(f"\n⚠️ {w}" for w in warnings)
    discord_post(webhook, content=header + note)

    items = []
    for rank, p in enumerate(chosen, 1):
        thumb, name, mime = p.get("thumb"), None, None
        if thumb:
            mime = sniff_mime(thumb)
            name = f"reel_{rank}.{ {'image/png': 'png', 'image/webp': 'webp'}.get(mime, 'jpg') }"
        items.append({"embed": build_embed(rank, p, name),
                      "file": (name, thumb, mime) if thumb else None})

    for chunk in chunk_items(items):
        discord_post(webhook,
                     embeds=[c["embed"] for c in chunk],
                     files=[c["file"] for c in chunk if c["file"]] or None)
        time.sleep(1)

    save_sent(sent + [p["id"] for p in chosen])
    log(f"Posted {len(chosen)} reels and saved their IDs to sent.json")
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
